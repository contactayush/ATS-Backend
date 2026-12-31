import hashlib
from datetime import datetime, date, time, timedelta
from typing import Literal, Optional, Dict, Any, List
from fastapi import APIRouter, HTTPException, Depends
from fastapi.security.api_key import APIKey
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from core import *
import json
from firebase_admin import storage
from reportlab.lib import colors
from reportlab.lib.pagesizes import A2, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import (SimpleDocTemplate,Table,TableStyle,Paragraph,Spacer)
from reportlab.lib.units import mm
import csv
from io import BytesIO, StringIO
import uuid


admin_router = APIRouter()

class AdminDashboardHomeRequest(BaseModel):
    email: str
    zone_code: Optional[int] = None
    ward_code: Optional[int] = None

@admin_router.post("/admin-dashboard-home")
async def admin_dashboard_home(
    request: AdminDashboardHomeRequest,
    api_key=Depends(get_api_key)
):
    try:
        current_datetime = datetime.now(ist_timezone)
        current_date = current_datetime.date()
        
        with engine.begin() as conn:

            # ============================================================
            # 1. FETCH USER + STORED SCOPE
            # ============================================================

            admin_user = conn.execute(text("""SELECT admin_id AS user_id,full_name,role,status,scope FROM admin_users WHERE email = :email LIMIT 1"""),{"email": request.email}).mappings().fetchone()

            if not admin_user:
                raise HTTPException(status_code=404,detail="Admin user not found.")

            if admin_user["status"].lower() != "active":
                raise HTTPException(status_code=403,detail="User is inactive.")

            role = admin_user["role"]

            if role not in ("IT admin","Department Head","Zonal In-Charge","Sanitary Inspector"):
                raise HTTPException(status_code=403,detail="You do not have access to the admin dashboard.")

            # ============================================================
            # 2. PARSE STORED SCOPE
            # ============================================================

            scope = admin_user["scope"]

            if isinstance(scope, str):
                scope = json.loads(scope)

            if scope is None:
                scope = {}

            scope_type = scope.get("scope_type")

            # ============================================================
            # 3. DETERMINE EFFECTIVE DASHBOARD SCOPE
            # ============================================================

            scope_params = {}

            # ------------------------------------------------------------
            # IT ADMIN
            # ------------------------------------------------------------
            if role == "IT admin":

                # IT admin has access to all zones.
                # If zone_code is provided, use it as a dashboard filter.

                if request.zone_code is not None:

                    scope_condition = "AND w.zone_code = :scope_zone_code"
                    scope_params["scope_zone_code"] = request.zone_code

                else:

                    scope_condition = ""


            # ------------------------------------------------------------
            # DEPARTMENT HEAD
            # ------------------------------------------------------------
            elif role == "Department Head":

                if request.zone_code is not None:

                    scope_condition = "AND w.zone_code = :scope_zone_code"
                    scope_params["scope_zone_code"] = request.zone_code

                else:

                    scope_condition = ""


            # ------------------------------------------------------------
            # ZONAL IN-CHARGE
            # ------------------------------------------------------------
            elif role == "Zonal In-Charge":

                if scope_type != "zones":
                    raise HTTPException(status_code=403,detail="Invalid scope configured for Zonal In-Charge.")

                assigned_zone_codes = scope.get("zone_codes", [])

                if not isinstance(assigned_zone_codes, list):
                    raise HTTPException(status_code=403,detail="Invalid zone scope. zone_codes must be an array.")

                # Remove null values
                assigned_zone_codes = [zone_code for zone_code in assigned_zone_codes if zone_code is not None]

                if not assigned_zone_codes:
                    raise HTTPException(status_code=403,detail="No zones assigned to this Zonal In-Charge.")

                # --------------------------------------------------------
                # WARD FILTER
                # --------------------------------------------------------
                if request.ward_code is not None:

                    # Ward must be checked against the selected zone.
                    if request.zone_code is None:
                        raise HTTPException(status_code=400,detail="zone_code is required when ward_code is provided.")

                    # First verify zone access
                    if request.zone_code not in assigned_zone_codes:
                        raise HTTPException(status_code=403,detail="You do not have access to the requested zone.")

                    # Verify that the ward actually belongs to the requested zone
                    ward_exists = conn.execute(
                        text("""SELECT ward_code FROM wards WHERE ward_code = :ward_code AND zone_code = :zone_code AND is_active = 1 LIMIT 1"""),{"ward_code": request.ward_code,"zone_code": request.zone_code}).fetchone()

                    if ward_exists is None:
                        raise HTTPException(status_code=403,detail="You do not have access to the requested ward.")

                    scope_condition = """
                        AND w.zone_code = :scope_zone_code
                        AND w.ward_code = :scope_ward_code
                    """

                    scope_params["scope_zone_code"] = request.zone_code
                    scope_params["scope_ward_code"] = request.ward_code

                # --------------------------------------------------------
                # SPECIFIC ZONE FILTER
                # --------------------------------------------------------

                elif request.zone_code is not None:

                    # User can only filter to a zone that they are
                    # actually authorized to access.

                    if request.zone_code not in assigned_zone_codes:
                        raise HTTPException(status_code=403,detail="You do not have access to the requested zone.")

                    # Since the requested zone is already validated
                    # against the user's scope, use only that zone.

                    scope_condition = "AND w.zone_code = :scope_zone_code"

                    scope_params["scope_zone_code"] = request.zone_code

                # --------------------------------------------------------
                # NO SPECIFIC ZONE FILTER
                # --------------------------------------------------------

                else:

                    # User wants dashboard data for all assigned zones.

                    zone_placeholders = []

                    for index, zone_code in enumerate(assigned_zone_codes):

                        param_name = f"scope_zone_code_{index}"

                        zone_placeholders.append(f":{param_name}")

                        scope_params[param_name] = zone_code

                    scope_condition = (
                        f"AND w.zone_code IN ({', '.join(zone_placeholders)})"
                    )

            # ------------------------------------------------------------
            # SANITARY INSPECTOR
            # ------------------------------------------------------------

            elif role == "Sanitary Inspector":

                if scope_type != "wards":
                    raise HTTPException(status_code=403,detail="Invalid scope configured for Sanitary Inspector.")

                assigned_ward_codes = scope.get("ward_codes",[])

                if not isinstance(assigned_ward_codes, list):

                    raise HTTPException(status_code=403,detail="Invalid ward scope. ward_codes must be an array.")

                assigned_ward_codes = [ward_code for ward_code in assigned_ward_codes if ward_code is not None]

                if not assigned_ward_codes:

                    raise HTTPException(
                        status_code=403,
                        detail="No wards assigned to this Sanitary Inspector."
                    )
                # If ward_code is passed in payload, use only that ward
                if request.ward_code is not None:
                    if request.ward_code not in assigned_ward_codes:
                        raise HTTPException(status_code=403,detail="You do not have access to this ward.")

                    assigned_ward_codes = [request.ward_code]

                ward_placeholders = []

                for index, ward_code in enumerate(
                    assigned_ward_codes
                ):

                    param_name = f"scope_ward_code_{index}"

                    ward_placeholders.append(
                        f":{param_name}"
                    )

                    scope_params[param_name] = ward_code

                scope_condition = (
                    f"""
                    AND w.ward_code IN (
                        {", ".join(ward_placeholders)}
                    )
                    """
                )

            # ============================================================
            # 4. TOTAL WORKERS + WARDS + ZONES
            # ============================================================

            overview = conn.execute(
                text(f"""
                    SELECT
                        COUNT(*) AS total_workers,
                        COUNT(DISTINCT w.ward_code) AS total_wards,
                        COUNT(DISTINCT w.zone_code) AS total_zones
                    FROM workers w
                    WHERE w.status = 'Active'
                    {scope_condition}
                """),
                scope_params
            ).mappings().fetchone()

            total_workers = overview["total_workers"] or 0
            total_wards = overview["total_wards"] or 0
            total_zones = overview["total_zones"] or 0

            # ============================================================
            # SHIFT-WISE ATTENDANCE
            # ============================================================

            shift_summary_result = conn.execute(
                text(f"""
                    SELECT
                        sm.shift_id,
                        sm.shift_name,

                        COUNT(DISTINCT w.worker_id) AS total_workers,

                        COUNT(DISTINCT CASE
                            WHEN a.worker_id IS NOT NULL
                            THEN w.worker_id
                        END) AS present_workers,

                        COUNT(DISTINCT CASE
                            WHEN a.worker_id IS NULL
                            AND EXISTS (
                                SELECT 1
                                FROM leaves l
                                WHERE l.worker_id = w.worker_id
                                AND l.status = 'Approved'
                                AND l.start_date <= :current_date
                                AND (
                                    (
                                        l.end_date IS NULL
                                        AND l.start_date = :current_date
                                    )
                                    OR
                                    (
                                        l.end_date IS NOT NULL
                                        AND l.start_date <= :current_date
                                        AND l.end_date >= :current_date
                                    )
                                )
                                AND (
                                    l.shift_id IS NULL
                                    OR l.shift_id = sm.shift_id
                                )
                            )
                            THEN w.worker_id
                        END) AS on_leave_workers

                    FROM shift_master sm

                    INNER JOIN workers w
                        ON w.status = 'Active'

                    LEFT JOIN attendance_records a
                        ON a.worker_id = w.worker_id
                        AND a.attendance_date = :current_date
                        AND a.shift_id = sm.shift_id

                    WHERE sm.is_active = 1

                    {scope_condition}

                    GROUP BY
                        sm.shift_id,
                        sm.shift_name

                    ORDER BY sm.shift_id
                """),
                {
                    "current_date": current_date,
                    **scope_params
                }
            ).mappings().fetchall()


            shift_wise_data = []

            for row in shift_summary_result:

                shift_total_workers = row["total_workers"] or 0
                present_workers = row["present_workers"] or 0
                on_leave_workers = row["on_leave_workers"] or 0

                absent_workers = max(
                    shift_total_workers
                    - present_workers
                    - on_leave_workers,
                    0
                )

                present_percentage = (
                    round(
                        (present_workers / shift_total_workers) * 100,
                        2
                    )
                    if shift_total_workers
                    else 0
                )

                absent_percentage = (
                    round(
                        (absent_workers / shift_total_workers) * 100,
                        2
                    )
                    if shift_total_workers
                    else 0
                )

                leave_percentage = (
                    round(
                        (on_leave_workers / shift_total_workers) * 100,
                        2
                    )
                    if shift_total_workers
                    else 0
                )

                shift_wise_data.append({
                    "shift_id": row["shift_id"],
                    "shift_name": row["shift_name"],
                    "total_workers": shift_total_workers,

                    "present_workers": present_workers,
                    "present_percentage": present_percentage,

                    "absent_workers": absent_workers,
                    "absent_percentage": absent_percentage,

                    "on_leave_workers": on_leave_workers,
                    "leave_percentage": leave_percentage
                })

            # ============================================================
            # 11. LAST 8 WEEKS - TOTAL ATTENDANCE MARKINGS
            # ============================================================

            weekly_result = conn.execute(
                text(f"""
                    SELECT
                        DATE_SUB(
                            a.attendance_date,
                            INTERVAL WEEKDAY(a.attendance_date) DAY
                        ) AS week_start_date,
                        COUNT(*) AS total_attendance
                    FROM attendance_records a
                    INNER JOIN workers w
                        ON w.worker_id = a.worker_id
                    WHERE a.attendance_date >= DATE_SUB(
                        DATE_SUB(
                            :current_date,
                            INTERVAL WEEKDAY(:current_date) DAY
                        ),
                        INTERVAL 7 WEEK
                    )
                    AND a.attendance_date <= :current_date
                    AND w.status = 'Active'
                    {scope_condition}
                    GROUP BY DATE_SUB(
                        a.attendance_date,
                        INTERVAL WEEKDAY(a.attendance_date) DAY
                    )
                    ORDER BY week_start_date
                """),
                {
                    "current_date": current_date,
                    **scope_params
                }
            ).mappings().fetchall()

            weekly_data = [
                {
                    "week_start_date": row["week_start_date"],
                    "total_attendance": row["total_attendance"]
                }
                for row in weekly_result
            ]

            # ============================================================
            # 12. LAST 6 MONTHS - TOTAL ATTENDANCE MARKINGS
            # ============================================================

            monthly_result = conn.execute(
                text(f"""
                    SELECT
                        DATE_FORMAT(
                            a.attendance_date,
                            '%Y-%m'
                        ) AS month,
                        COUNT(*) AS total_attendance
                    FROM attendance_records a
                    INNER JOIN workers w
                        ON w.worker_id = a.worker_id
                    WHERE a.attendance_date >= DATE_FORMAT(
                        DATE_SUB(
                            :current_date,
                            INTERVAL 5 MONTH
                        ),
                        '%Y-%m-01'
                    )
                    AND a.attendance_date <= :current_date
                    AND w.status = 'Active'
                    {scope_condition}
                    GROUP BY DATE_FORMAT(
                        a.attendance_date,
                        '%Y-%m'
                    )
                    ORDER BY month
                """),
                {
                    "current_date": current_date,
                    **scope_params
                }
            ).mappings().fetchall()

            monthly_data = [
                {
                    "month": row["month"],
                    "total_attendance": row["total_attendance"]
                }
                for row in monthly_result
            ]

            # ============================================================
            # 13. PRESENT WORKERS PER SHIFT PER ZONE
            #     CURRENT DAY
            # ============================================================
            if role != "Sanitary Inspector":

                shift_zone_result = conn.execute(
                    text(f"""
                        SELECT
                            sm.shift_id,
                            z.zone_name,
                            z.zone_code,

                            COUNT(
                                DISTINCT CASE
                                    WHEN a.worker_id IS NOT NULL
                                    THEN w.worker_id
                                END
                            ) AS present_workers,

                            COUNT(DISTINCT w.worker_id) AS total_workers

                        FROM shift_master sm

                        INNER JOIN workers w
                            ON w.status = 'Active'

                        INNER JOIN zones z
                            ON z.zone_code = w.zone_code

                        LEFT JOIN attendance_records a
                            ON a.worker_id = w.worker_id
                        AND a.attendance_date = :current_date
                        AND a.shift_id = sm.shift_id

                        WHERE sm.is_active = 1
                        {scope_condition}

                        GROUP BY
                            sm.shift_id,
                            z.zone_name,
                            z.zone_code

                        ORDER BY
                            sm.shift_id,
                            z.zone_code
                    """),
                    {
                        "current_date": current_date,
                        **scope_params
                    }
                ).mappings().fetchall()


                shift_zone_data = [
                    {
                        "shift_id": row["shift_id"],
                        "zone_name": row["zone_name"],
                        "zone_code": row["zone_code"],
                        "present_workers": row["present_workers"],
                        "total_workers": row["total_workers"]
                    }
                    for row in shift_zone_result
                ]

            else:
                shift_zone_data = []

            current_time = datetime.now(ist_timezone).time()

            active_shift_result = conn.execute(
                text("""
                    SELECT shift_id, shift_name
                    FROM shift_master
                    WHERE start_time <= :current_time
                    AND end_time > :current_time
                    LIMIT 1
                """),
                {"current_time": current_time}
            ).mappings().fetchone()

            active_shift_id = (active_shift_result["shift_id"] if active_shift_result else None)

            active_shift_name = (active_shift_result["shift_name"] if active_shift_result else None)

            # ============================================================
            # 15. LOWEST 3 WARDS - CURRENT ACTIVE SHIFT
            # ============================================================

            late_workers = []

            if role == "Sanitary Inspector":

                ward_attendance_result = conn.execute(
                    text(f"""
                        SELECT
                            wd.ward_code,
                            wd.ward_name,

                            sm.shift_id,
                            sm.shift_name,

                            COUNT(DISTINCT w.worker_id) AS total_workers,

                            COUNT(DISTINCT CASE
                                WHEN a.worker_id IS NOT NULL
                                THEN w.worker_id
                            END) AS present_workers,

                            COUNT(DISTINCT CASE
                                WHEN a.worker_id IS NULL
                                AND EXISTS (
                                    SELECT 1
                                    FROM leaves l
                                    WHERE l.worker_id = w.worker_id
                                    AND l.status = 'Approved'
                                    AND l.start_date <= :current_date
                                    AND (
                                        (
                                            l.end_date IS NULL
                                            AND l.start_date = :current_date
                                        )
                                        OR
                                        (
                                            l.end_date IS NOT NULL
                                            AND l.start_date <= :current_date
                                            AND l.end_date >= :current_date
                                        )
                                    )
                                    AND (
                                        l.shift_id IS NULL
                                        OR l.shift_id = sm.shift_id
                                    )
                                )
                                THEN w.worker_id
                            END) AS on_leave_workers

                        FROM wards wd

                        INNER JOIN workers w
                            ON w.ward_code = wd.ward_code
                            AND w.status = 'Active'

                        CROSS JOIN shift_master sm

                        LEFT JOIN attendance_records a
                            ON a.worker_id = w.worker_id
                            AND a.attendance_date = :current_date
                            AND a.shift_id = sm.shift_id

                        WHERE wd.is_active = 1
                        AND sm.is_active = 1

                        {scope_condition}

                        GROUP BY
                            wd.ward_code,
                            wd.ward_name,
                            sm.shift_id,
                            sm.shift_name

                        ORDER BY
                            wd.ward_code,
                            sm.shift_id
                    """),
                    {
                        "current_date": current_date,
                        **scope_params
                    }
                ).mappings().fetchall()

                ward_wise_attendance = []

                for row in ward_attendance_result:

                    total_workers = row["total_workers"] or 0
                    present_workers = row["present_workers"] or 0
                    on_leave_workers = row["on_leave_workers"] or 0

                    # Attendance has priority over leave.
                    absent_workers = max(
                        total_workers
                        - present_workers
                        - on_leave_workers,
                        0
                    )

                    present_percentage = (
                        round(
                            (present_workers / total_workers) * 100,
                            2
                        )
                        if total_workers
                        else 0
                    )

                    absent_percentage = (
                        round(
                            (absent_workers / total_workers) * 100,
                            2
                        )
                        if total_workers
                        else 0
                    )

                    leave_percentage = (
                        round(
                            (on_leave_workers / total_workers) * 100,
                            2
                        )
                        if total_workers
                        else 0
                    )

                    ward_wise_attendance.append({
                        "ward_code": row["ward_code"],
                        "ward_name": row["ward_name"],

                        "shift_id": row["shift_id"],
                        "shift_name": row["shift_name"],

                        "total_workers": total_workers,

                        "present_workers": present_workers,
                        "present_percentage": present_percentage,

                        "absent_workers": absent_workers,
                        "absent_percentage": absent_percentage,

                        "on_leave_workers": on_leave_workers,
                        "leave_percentage": leave_percentage
                    })

                late_workers_result = conn.execute(
                    text(f"""
                        SELECT
                            w.worker_id,
                            w.full_name AS worker_name,
                            w.ward_code,
                            a.shift_id,
                            sm.shift_name,
                            a.captured_at
                        FROM attendance_records a

                        INNER JOIN workers w
                            ON w.worker_id = a.worker_id
                            AND w.status = 'Active'

                        LEFT JOIN shift_master sm
                            ON sm.shift_id = a.shift_id

                        WHERE a.attendance_date = :current_date
                        AND a.punctuality_status = 'Late'

                        {scope_condition}

                        ORDER BY
                            a.captured_at DESC
                    """),
                    {
                        "current_date": current_date,
                        **scope_params
                    }
                ).mappings().fetchall()

                late_workers = [
                    {
                        "worker_name": row["worker_name"],
                        "ward_code": row["ward_code"],
                        "shift_name": row["shift_name"],
                        "attendance_time": row["captured_at"]
                    }
                    for row in late_workers_result
                ]


                lowest_wards = []

            else:

                ward_wise_attendance = []
                lowest_wards = []

                lowest_wards_result = conn.execute(
                    text(f"""
                        SELECT
                            wd.ward_code,
                            wd.ward_name,
                            z.zone_name,
                            z.zone_code,
                            s.supervisor_id,
                            s.full_name AS supervisor_name,

                            COUNT(
                                DISTINCT CASE
                                    WHEN a.worker_id IS NOT NULL
                                    THEN w.worker_id
                                END
                            ) AS present_workers,

                            COUNT(DISTINCT w.worker_id) AS total_workers

                        FROM wards wd

                        INNER JOIN workers w
                            ON w.ward_code = wd.ward_code
                            AND w.status = 'Active'

                        LEFT JOIN zones z
                            ON z.zone_code = wd.zone_code

                        LEFT JOIN supervisors s
                            ON s.ward_code = wd.ward_code
                            AND s.status = 'active'

                        LEFT JOIN attendance_records a
                            ON a.worker_id = w.worker_id
                            AND a.attendance_date = :current_date
                            AND a.shift_id = :active_shift_id

                        WHERE wd.is_active = 1
                        {scope_condition}

                        GROUP BY
                            wd.ward_code,
                            wd.ward_name,
                            z.zone_name,
                            z.zone_code,
                            s.supervisor_id,
                            s.full_name

                        ORDER BY
                            (
                                COUNT(
                                    DISTINCT CASE
                                        WHEN a.worker_id IS NOT NULL
                                        THEN w.worker_id
                                    END
                                ) / NULLIF(
                                    COUNT(DISTINCT w.worker_id),
                                    0
                                )
                            ) ASC,
                            wd.ward_code ASC

                        LIMIT 3
                    """),
                    {
                        "current_date": current_date,
                        "active_shift_id": active_shift_id,
                        **scope_params
                    }
                ).mappings().fetchall()

                lowest_wards = [
                    {
                        "ward_code": row["ward_code"],
                        "ward_name": row["ward_name"],
                        "zone_name": row["zone_name"],
                        "zone_code": row["zone_code"],
                        "supervisor_id": row["supervisor_id"],
                        "supervisor_name": row["supervisor_name"],
                        "shift_name": active_shift_name,
                        "present_workers": row["present_workers"],
                        "total_workers": row["total_workers"],
                        "percentage": (
                            round(
                                (
                                    row["present_workers"]
                                    / row["total_workers"]
                                ) * 100,
                                2
                            )
                            if row["total_workers"]
                            else 0
                        )
                    }
                    for row in lowest_wards_result
                ]

            # ============================================================
            # 16. RESPONSE
            # ============================================================

            return {
                "user": {
                    "user_id": admin_user["user_id"],
                    "full_name": admin_user["full_name"],
                    "role": role
                },

                "scope": scope,

                "overview": {
                    "total_workers": total_workers,
                    "total_wards": total_wards,
                    "total_zones": total_zones
                },

                "shift_wise_attendance": shift_wise_data,
                "weekly_attendance": weekly_data,
                "monthly_attendance": monthly_data,
                "shift_zone_attendance": ([] if role == "Sanitary Inspector" else shift_zone_data),
                "ward_wise_attendance": (ward_wise_attendance if role == "Sanitary Inspector" else []),
                "lowest_3_wards": ([] if role == "Sanitary Inspector" else lowest_wards),
                "late_workers": (late_workers if role == "Sanitary Inspector" else []),
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to fetch admin dashboard: {str(e)}")

class GetWorkersRequest(BaseModel):
    email: str
    day: Optional[date] = None

@admin_router.post("/workers")
async def get_all_workers(
    request: GetWorkersRequest,
    api_key=Depends(get_api_key)
):
    try:
        # ==========================================
        # SELECT DATE + CURRENT IST TIME
        # ==========================================

        current_datetime = datetime.now(ist_timezone)

        selected_date = (
            request.day
            if request.day is not None
            else current_datetime.date()
        )

        current_date = current_datetime.date()
        current_time = current_datetime.time()

        with engine.begin() as conn:

            # ==========================================
            # FETCH SHIFT TIMINGS
            # ==========================================

            shifts = conn.execute(
                text("""
                    SELECT
                        shift_id,
                        start_time,
                        end_time
                    FROM shift_master
                    WHERE shift_id IN (1, 2)
                """)
            ).mappings().all()

            shift_timings = {
                shift["shift_id"]: shift
                for shift in shifts
            }

            if 1 not in shift_timings or 2 not in shift_timings:
                raise HTTPException(
                    status_code=500,
                    detail="Shift configuration not found."
                )

            shift_1 = shift_timings[1]
            shift_2 = shift_timings[2]

            # ==========================================
            # FETCH ADMIN USER + SCOPE
            # ==========================================

            admin_user = conn.execute(
                text("""
                    SELECT
                        admin_id AS user_id,
                        role,
                        status,
                        scope
                    FROM admin_users
                    WHERE email = :email
                    LIMIT 1
                """),
                {
                    "email": request.email
                }
            ).mappings().fetchone()

            if not admin_user:
                raise HTTPException(
                    status_code=404,
                    detail="Admin user not found."
                )

            if admin_user["status"].lower() != "active":
                raise HTTPException(
                    status_code=403,
                    detail="User is inactive."
                )

            role = admin_user["role"]

            if role not in (
                "IT admin",
                "Department Head",
                "Zonal In-Charge",
                "Sanitary Inspector"
            ):
                raise HTTPException(
                    status_code=403,
                    detail="You do not have access to workers."
                )

            # ==========================================
            # PARSE SCOPE
            # ==========================================

            scope = admin_user["scope"]

            if isinstance(scope, str):
                scope = json.loads(scope)

            if scope is None:
                scope = {}

            scope_type = scope.get("scope_type")
            scope_params = {}

            # ==========================================
            # BUILD ZONE ACCESS CONDITION
            # ==========================================

            if role == "IT admin":

                scope_condition = ""

            elif role == "Department Head":

                scope_condition = ""

            elif role == "Zonal In-Charge":

                if scope_type != "zones":
                    raise HTTPException(
                        status_code=403,
                        detail="Invalid scope configured for Zonal In-Charge."
                    )

                assigned_zone_codes = scope.get("zone_codes", [])

                if not isinstance(assigned_zone_codes, list):
                    raise HTTPException(
                        status_code=403,
                        detail="Invalid zone scope. zone_codes must be an array."
                    )

                assigned_zone_codes = [
                    zone_code
                    for zone_code in assigned_zone_codes
                    if zone_code is not None
                ]

                if not assigned_zone_codes:
                    raise HTTPException(
                        status_code=403,
                        detail="No zones assigned to this Zonal In-Charge."
                    )

                # One bind parameter per zone
                zone_placeholders = []

                for index, zone_code in enumerate(assigned_zone_codes):
                    param_name = f"scope_zone_code_{index}"

                    zone_placeholders.append(
                        f":{param_name}"
                    )

                    scope_params[param_name] = zone_code

                scope_condition = (
                    f"AND w.zone_code IN "
                    f"({', '.join(zone_placeholders)})"
                )

            elif role == "Sanitary Inspector":

                if scope_type != "wards":
                    raise HTTPException(
                        status_code=403,
                        detail="Invalid scope configured for Sanitary Inspector."
                    )

                assigned_ward_codes = scope.get("ward_codes", [])

                if not isinstance(assigned_ward_codes, list):
                    raise HTTPException(
                        status_code=403,
                        detail="Invalid ward scope. ward_codes must be an array."
                    )

                assigned_ward_codes = [
                    ward_code
                    for ward_code in assigned_ward_codes
                    if ward_code is not None
                ]

                if not assigned_ward_codes:
                    raise HTTPException(status_code=403,detail="No wards assigned to this Sanitary Inspector.")

                ward_placeholders = []

                for index, ward_code in enumerate(assigned_ward_codes):
                    param_name = f"scope_ward_code_{index}"

                    ward_placeholders.append(f":{param_name}")

                    scope_params[param_name] = ward_code

                scope_condition = (
                    f"AND w.ward_code IN "
                    f"({', '.join(ward_placeholders)})"
                )

            # ==========================================
            # FETCH WORKERS
            # ==========================================

            workers = conn.execute(
                text(f"""
                    SELECT
                        w.worker_id,
                        w.full_name AS worker_name,
                        w.ward_code,
                        wd.ward_name,
                        w.zone_code,
                        w.designation,
                        w.face_reference_photo_url,

                        /* =========================
                           SHIFT 1 STATUS
                           ========================= */

                        CASE
                            /* 1. LEAVE HAS HIGHEST PRIORITY */
                            WHEN EXISTS (
                                SELECT 1
                                FROM leaves l
                                WHERE l.worker_id = w.worker_id
                                AND (
                                    l.shift_id IS NULL
                                    OR l.shift_id = 1
                                )
                                AND LOWER(TRIM(l.status)) = 'approved'
                                AND (
                                    (
                                        l.end_date IS NULL
                                        AND l.start_date = :selected_date
                                    )
                                    OR
                                    (
                                        l.end_date IS NOT NULL
                                        AND l.start_date <= :selected_date
                                        AND l.end_date >= :selected_date
                                    )
                                )
                            )
                            THEN 'On Leave'

                            /* 2. ATTENDANCE */
                            WHEN ar1.worker_id IS NOT NULL
                            THEN 'Present'

                            /* 3. FUTURE DATE */
                            WHEN :selected_date > :current_date
                            THEN 'Not Marked'

                            /* 4. CURRENT DATE, SHIFT NOT ENDED */
                            WHEN :selected_date = :current_date
                                AND :current_time < :shift_1_end
                            THEN 'Not Marked'

                            /* 5. PAST DATE OR SHIFT ENDED */
                            ELSE 'Absent'
                        END AS shift_1_status,

                        JSON_UNQUOTE(
                            JSON_EXTRACT(
                                ar1.geofencing_data,
                                '$.geofencing_status'
                            )
                        ) AS shift_1_geofencing_status,

                        ar1.captured_photo_url
                            AS shift_1_captured_photo_url,
                        
                        ar1.captured_at 
                            AS shift_1_attendance_time,

                        CASE
                            WHEN ar1.worker_id IS NULL
                            THEN NULL

                            WHEN LOWER(TRIM(ar1.punctuality_status)) = 'late'
                            THEN 'Late'

                            ELSE 'On Time'
                        END AS shift_1_punctuality_status,

                        /* =========================
                           SHIFT 2 STATUS
                           ========================= */

                        CASE
                            /* 1. LEAVE HAS HIGHEST PRIORITY */
                            WHEN EXISTS (
                                SELECT 1
                                FROM leaves l
                                WHERE l.worker_id = w.worker_id
                                AND (
                                    l.shift_id IS NULL
                                    OR l.shift_id = 2
                                )
                                AND LOWER(TRIM(l.status)) = 'approved'
                                AND (
                                    (
                                        l.end_date IS NULL
                                        AND l.start_date = :selected_date
                                    )
                                    OR
                                    (
                                        l.end_date IS NOT NULL
                                        AND l.start_date <= :selected_date
                                        AND l.end_date >= :selected_date
                                    )
                                )
                            )
                            THEN 'On Leave'

                            /* 2. ATTENDANCE */
                            WHEN ar2.worker_id IS NOT NULL
                            THEN 'Present'

                            /* 3. FUTURE DATE */
                            WHEN :selected_date > :current_date
                            THEN 'Not Marked'

                            /* 4. CURRENT DATE, SHIFT NOT ENDED */
                            WHEN :selected_date = :current_date
                                AND :current_time < :shift_2_end
                            THEN 'Not Marked'

                            /* 5. PAST DATE OR SHIFT ENDED */
                            ELSE 'Absent'
                        END AS shift_2_status,

                        JSON_UNQUOTE(
                            JSON_EXTRACT(
                                ar2.geofencing_data,
                                '$.geofencing_status'
                            )
                        ) AS shift_2_geofencing_status,

                        ar2.captured_photo_url
                            AS shift_2_captured_photo_url,

                        ar2.captured_at
                            AS shift_2_attendance_time,

                        CASE
                            WHEN ar2.worker_id IS NULL
                            THEN NULL

                            WHEN LOWER(TRIM(ar2.punctuality_status)) = 'late'
                            THEN 'Late'

                            ELSE 'On Time'
                        END AS shift_2_punctuality_status

                    FROM workers w

                    LEFT JOIN wards wd
                        ON wd.ward_code = w.ward_code

                    LEFT JOIN attendance_records ar1
                        ON ar1.worker_id = w.worker_id
                        AND ar1.shift_id = 1
                        AND ar1.attendance_date = :selected_date

                    LEFT JOIN attendance_records ar2
                        ON ar2.worker_id = w.worker_id
                        AND ar2.shift_id = 2
                        AND ar2.attendance_date = :selected_date

                    WHERE 1 = 1

                    {scope_condition}

                    ORDER BY w.full_name
                """),
                {
                    "selected_date": selected_date,
                    "current_date": current_date,
                    "current_time": current_time,

                    # Values fetched from shift_master
                    "shift_1_end": shift_1["end_time"],
                    "shift_2_end": shift_2["end_time"],

                    **scope_params
                }
            ).mappings().all()

        return {
            "date": str(selected_date),
            "total_workers": len(workers),
            "workers": [dict(worker) for worker in workers]
        }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch workers: {str(e)}"
        )

class WardAttendanceReportRequest(BaseModel):
    email: str
    from_date: Optional[date] = None
    to_date: Optional[date] = None

@admin_router.post("/ward-attendance-report")
async def ward_attendance_report(
    request: WardAttendanceReportRequest,
    api_key=Depends(get_api_key)
):
    try:
        current_date = datetime.now(ist_timezone).date()

        # =========================================================
        # 1. DETERMINE REPORT DATE RANGE
        # =========================================================

        is_default_date_filter = (
            (
                request.from_date is None
                and request.to_date is None
            )
            or
            (
                request.from_date == current_date
                and request.to_date is None
            )
            or
            (
                request.from_date is None
                and request.to_date == current_date
            )
            or
            (
                request.from_date == current_date
                and request.to_date == current_date
            )
        )

        if is_default_date_filter:

            # =====================================================
            # DEFAULT
            # =====================================================

            # Normal attendance report = TODAY only
            from_date = current_date
            to_date = current_date

            # Continuous low attendance = LAST 3 DAYS
            low_attendance_from_date = current_date - timedelta(days=2)
            low_attendance_to_date = current_date

        else:

            # =====================================================
            # CUSTOM DATE FILTER
            # =====================================================

            if (request.from_date is not None and request.to_date is None):
            
                from_date = request.from_date
                to_date = current_date

            elif (request.from_date is None and request.to_date is not None):
                
                from_date = current_date
                to_date = request.to_date

            else:
                
                from_date = request.from_date
                to_date = request.to_date

            if from_date > to_date:
                raise HTTPException(status_code=400,detail="from_date cannot be greater than to_date.")

            # =====================================================
            # CUSTOM RANGE FOR LOW ATTENDANCE
            # =====================================================

            low_attendance_from_date = from_date
            low_attendance_to_date = to_date

        # =========================================================
        # 2. ACTUAL DATABASE FETCH RANGE
        # =========================================================

        # Default:
        #   from_date = today
        #   low_attendance_from_date = today - 2 days
        #
        # Therefore DB must fetch last 3 days.
        #
        # Filter:
        #   Both ranges are identical.
        #
        data_from_date = min(from_date,low_attendance_from_date)

        data_to_date = max(to_date,low_attendance_to_date)

        with engine.begin() as conn:

            # =====================================================
            # 3. FETCH ADMIN USER
            # =====================================================

            admin_query = text("""
                SELECT
                    admin_id AS user_id,
                    full_name,
                    role,
                    status,
                    scope
                FROM admin_users
                WHERE email = :email
                LIMIT 1
            """)

            admin = conn.execute(
                admin_query,
                {"email": request.email}
            ).mappings().fetchone()

            if not admin:
                raise HTTPException(status_code=404,detail="Admin user not found.")

            if str(admin["status"]).lower() != "active":
                raise HTTPException(status_code=403,detail="Admin user is inactive.")

            role = admin["role"]

            allowed_roles = [
                "IT admin",
                "Department Head",
                "Zonal In-Charge",
                "Sanitary Inspector"
            ]

            if role not in allowed_roles:
                raise HTTPException(
                    status_code=403,
                    detail="You do not have access to this report."
                )

            # =====================================================
            # 4. BUILD ZONE ACCESS CONDITION
            # =====================================================

            zone_condition = ""
            ward_condition = ""
            supervisor_ward_condition= ""
            scope_params = {}

            if role == "Zonal In-Charge":

                scope = admin["scope"]

                if isinstance(scope, str):
                    try:
                        scope = json.loads(scope)
                    except json.JSONDecodeError:
                        raise HTTPException(
                            status_code=500,
                            detail="Invalid admin scope configuration."
                        )

                if not isinstance(scope, dict):
                    raise HTTPException(
                        status_code=500,
                        detail="Invalid admin scope configuration."
                    )

                if scope.get("scope_type") != "zones":
                    raise HTTPException(status_code=403,detail="Invalid zone access configuration.")

                assigned_zone_codes = scope.get("zone_codes",[])

                if (
                    not isinstance(assigned_zone_codes, list)
                    or not assigned_zone_codes
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="No zones are assigned to this user."
                    )

                zone_placeholders = []

                for index, zone_code in enumerate(
                    assigned_zone_codes
                ):

                    param_name = f"scope_zone_code_{index}"

                    zone_placeholders.append(
                        f":{param_name}"
                    )

                    scope_params[param_name] = zone_code

                zone_condition = f"""
                    AND z.zone_code IN (
                        {", ".join(zone_placeholders)}
                    )
                """

            elif role == "Sanitary Inspector":

                scope = admin["scope"]

                if isinstance(scope, str):
                    try:
                        scope = json.loads(scope)
                    except json.JSONDecodeError:
                        raise HTTPException(
                            status_code=500,
                            detail="Invalid admin scope configuration."
                        )

                if not isinstance(scope, dict):
                    raise HTTPException(
                        status_code=500,
                        detail="Invalid admin scope configuration."
                    )

                if scope.get("scope_type") != "wards":
                    raise HTTPException(
                        status_code=403,
                        detail="Invalid ward access configuration."
                    )

                assigned_ward_codes = scope.get("ward_codes", [])

                if (
                    not isinstance(assigned_ward_codes, list)
                    or not assigned_ward_codes
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="No wards are assigned to this user."
                    )

                ward_placeholders = []

                for index, ward_code in enumerate(assigned_ward_codes):

                    param_name = f"scope_ward_code_{index}"

                    ward_placeholders.append(
                        f":{param_name}"
                    )

                    scope_params[param_name] = ward_code

                # SI access is based ONLY on assigned wards
                ward_condition = f"""
                    AND w.ward_code IN (
                        {", ".join(ward_placeholders)}
                    )
                """
                supervisor_ward_condition = f"""
                    AND s.ward_code IN (
                        {", ".join(ward_placeholders)}
                    )
                """

            # =====================================================
            # 5. FETCH SHIFTS
            # =====================================================

            shift_query = text("""
                SELECT
                    shift_id,
                    start_time,
                    end_time
                FROM shift_master
                ORDER BY shift_id
            """)

            shift_rows = conn.execute(
                shift_query
            ).mappings().all()

            if not shift_rows:
                raise HTTPException(
                    status_code=404,
                    detail="No shifts found in shift_master."
                )

            shift_ids = [
                row["shift_id"]
                for row in shift_rows
            ]

            shift_placeholders = []

            for index, shift_id in enumerate(shift_ids):
                shift_placeholders.append(
                    f":shift_id_{index}"
                )

            shift_params = {
                f"shift_id_{index}": shift_id
                for index, shift_id in enumerate(shift_ids)
            }

            # =====================================================
            # 6. FETCH ZONES + WARDS
            # =====================================================

            zones_wards_query = text(f"""
                SELECT
                    z.zone_code,
                    z.zone_name,
                    w.ward_code,
                    w.ward_name
                FROM zones z
                INNER JOIN wards w
                    ON w.zone_code = z.zone_code
                WHERE 1 = 1
                {zone_condition}
                {ward_condition}
                ORDER BY
                    z.zone_name,
                    w.ward_name
            """)

            zones_wards_params = {}
            zones_wards_params.update(scope_params)

            ward_rows = conn.execute(zones_wards_query,zones_wards_params).mappings().all()

            if not ward_rows:
                return {
                    "from_date": from_date,
                    "to_date": to_date,
                    "summary": {
                        "wards_above_90": 0,
                        "wards_80_to_90": 0,
                        "wards_below_80": 0,
                        "wards_no_attendance": 0
                    },
                    "continuous_low_attendance": [],
                    "zones": []
                }

            # =====================================================
            # 7. FETCH WORKERS
            # =====================================================

            workers_query = text(f"""
                SELECT
                    w.worker_id,
                    w.ward_code
                FROM workers w
                INNER JOIN wards wd
                    ON wd.ward_code = w.ward_code
                INNER JOIN zones z
                    ON z.zone_code = wd.zone_code
                WHERE w.status = 'Active'
                {zone_condition}
                {ward_condition}
            """)

            workers_params = {}
            workers_params.update(scope_params)

            worker_rows = conn.execute(
                workers_query,
                workers_params
            ).mappings().all()

            workers_by_ward = {}

            for worker in worker_rows:

                ward_code = worker["ward_code"]

                workers_by_ward.setdefault(ward_code,set()).add(worker["worker_id"])

            # =====================================================
            # 8. FETCH ATTENDANCE
            #
            # Default:
            #   Last 3 days
            #
            # Filter:
            #   Entire selected range
            # =====================================================

            attendance_query = text(f"""
                SELECT
                    ar.worker_id,
                    ar.shift_id,
                    ar.attendance_date
                FROM attendance_records ar
                INNER JOIN workers w
                    ON w.worker_id = ar.worker_id
                INNER JOIN wards wd
                    ON wd.ward_code = w.ward_code
                INNER JOIN zones z
                    ON z.zone_code = wd.zone_code
                WHERE ar.attendance_date BETWEEN :data_from_date
                                              AND :data_to_date
                  AND ar.shift_id IN (
                      {", ".join(shift_placeholders)}
                  )
                  {zone_condition}
                  {ward_condition}
            """)

            attendance_params = {
                "data_from_date": data_from_date,
                "data_to_date": data_to_date
            }

            attendance_params.update(shift_params)
            attendance_params.update(scope_params)

            attendance_rows = conn.execute(
                attendance_query,
                attendance_params
            ).mappings().all()

            attendance_set = set()

            for row in attendance_rows:

                attendance_set.add(
                    (
                        row["worker_id"],
                        row["shift_id"],
                        row["attendance_date"]
                    )
                )

            # =====================================================
            # 9. FETCH APPROVED LEAVES
            # =====================================================

            leaves_query = text(f"""
                SELECT
                    l.worker_id,
                    l.shift_id,
                    l.start_date,
                    l.end_date
                FROM leaves l
                INNER JOIN workers w
                    ON w.worker_id = l.worker_id
                INNER JOIN wards wd
                    ON wd.ward_code = w.ward_code
                INNER JOIN zones z
                    ON z.zone_code = wd.zone_code
                WHERE LOWER(TRIM(l.status)) = 'approved'
                  AND l.start_date <= :data_to_date
                  AND (
                        l.end_date IS NULL
                        OR l.end_date >= :data_from_date
                  )
                  AND (
                        l.shift_id IN (
                            {", ".join(shift_placeholders)}
                        )
                        OR l.shift_id IS NULL
                  )
                  {zone_condition}
                  {ward_condition}
            """)

            leaves_params = {
                "data_from_date": data_from_date,
                "data_to_date": data_to_date
            }

            leaves_params.update(shift_params)
            leaves_params.update(scope_params)

            leave_rows = conn.execute(
                leaves_query,
                leaves_params
            ).mappings().all()

            # =====================================================
            # 10. STORE LEAVE DATA
            # =====================================================

            approved_leaves = []

            for leave in leave_rows:

                approved_leaves.append(
                    {
                        "worker_id": leave["worker_id"],
                        "shift_id": leave["shift_id"],
                        "start_date": leave["start_date"],
                        "end_date": leave["end_date"]
                    }
                )

            def is_worker_on_leave(
                worker_id,
                shift_id,
                selected_date
            ):
                for leave in approved_leaves:

                    if leave["worker_id"] != worker_id:
                        continue

                    if leave["shift_id"] not in (None, shift_id):
                        continue

                    start_date = leave["start_date"]
                    end_date = leave["end_date"]

                    # Single-day leave
                    # If end_date is NULL, treat it as only start_date
                    if end_date is None:
                        if selected_date == start_date:
                            return True
                        continue

                    # Multi-day leave
                    if start_date <= selected_date <= end_date:
                        return True

                return False

            # =====================================================
            # 11. FETCH SUPERVISORS
            # =====================================================

            supervisor_query = text(f"""
                SELECT
                    s.ward_code,
                    s.supervisor_id,
                    au.full_name AS supervisor_name
                FROM supervisors s
                LEFT JOIN admin_users au
                    ON au.admin_id = s.supervisor_id
                INNER JOIN wards wd
                    ON wd.ward_code = s.ward_code
                INNER JOIN zones z
                    ON z.zone_code = wd.zone_code
                WHERE 1 = 1
                {zone_condition}
                {supervisor_ward_condition}
                ORDER BY s.ward_code
            """)

            supervisor_params = {}
            supervisor_params.update(scope_params)

            supervisor_rows = conn.execute(
                supervisor_query,
                supervisor_params
            ).mappings().all()

            supervisor_by_ward = {}

            for supervisor in supervisor_rows:

                ward_code = supervisor["ward_code"]

                if ward_code not in supervisor_by_ward:

                    supervisor_by_ward[ward_code] = {
                        "supervisor_id": supervisor["supervisor_id"],
                        "supervisor_name": supervisor["supervisor_name"]
                    }

            # =====================================================
            # 12. BUILD NORMAL REPORT DATE LIST
            #
            # Default:
            #   TODAY ONLY
            #
            # Filter:
            #   ENTIRE SELECTED RANGE
            # =====================================================

            report_dates = []

            current = from_date

            while current <= to_date:

                report_dates.append(current)

                current += timedelta(days=1)

            # =====================================================
            # 13. BUILD LOW ATTENDANCE DATE LIST
            #
            # Default:
            #   LAST 3 DAYS
            #
            # Filter:
            #   ENTIRE SELECTED RANGE
            # =====================================================

            low_attendance_dates = []

            current = low_attendance_from_date

            while current <= low_attendance_to_date:

                low_attendance_dates.append(current)

                current += timedelta(days=1)

            # =====================================================
            # 14. BUILD REPORT
            # =====================================================

            zones_data = {}

            summary = {
                "wards_above_90": 0,
                "wards_80_to_90": 0,
                "wards_below_80": 0,
                "wards_no_attendance": 0
            }

            continuous_low_attendance = []

            required_low_streak = len(low_attendance_dates)

            for ward_row in ward_rows:

                zone_code = ward_row["zone_code"]
                ward_code = ward_row["ward_code"]

                # -------------------------------------------------
                # Zone initialization
                # -------------------------------------------------

                if zone_code not in zones_data:

                    zones_data[zone_code] = {
                        "zone_code": ward_row["zone_code"],
                        "zone_name": ward_row["zone_name"],
                        "wards": []
                    }

                worker_ids = workers_by_ward.get(
                    ward_code,
                    set()
                )

                # =================================================
                # NORMAL REPORT
                #
                # Default -> TODAY
                # Filter -> SELECTED RANGE
                # =================================================

                shift_stats = {}

                for shift in shift_rows:

                    shift_id = shift["shift_id"]

                    shift_stats[shift_id] = {
                        "present": 0,
                        "expected": 0
                    }

                    for selected_date in report_dates:

                        for worker_id in worker_ids:

                            if is_worker_on_leave(
                                worker_id,
                                shift_id,
                                selected_date
                            ):
                                continue

                            shift_stats[shift_id]["expected"] += 1

                            if (
                                worker_id,
                                shift_id,
                                selected_date
                            ) in attendance_set:

                                shift_stats[shift_id]["present"] += 1

                # -------------------------------------------------
                # Calculate shift averages
                # -------------------------------------------------

                shift_reports = []

                total_present = 0
                total_expected = 0

                for shift in shift_rows:

                    shift_id = shift["shift_id"]

                    present = shift_stats[shift_id]["present"]
                    expected = shift_stats[shift_id]["expected"]

                    if expected > 0:

                        percentage = round(
                            (present / expected) * 100,
                            2
                        )

                    else:

                        percentage = None

                    shift_reports.append(
                        {
                            "shift_id": shift_id,
                            "start_time": str(
                                shift["start_time"]
                            ),
                            "end_time": str(
                                shift["end_time"]
                            ),
                            "average_attendance_percentage": percentage,
                            "total_present": present,
                            "total_expected": expected
                        }
                    )

                    total_present += present
                    total_expected += expected

                # -------------------------------------------------
                # Combined ward average
                # -------------------------------------------------

                if total_expected > 0:

                    ward_average = round(
                        (total_present / total_expected) * 100,
                        2
                    )

                else:

                    ward_average = None

                has_attendance = total_present > 0

                # -------------------------------------------------
                # Summary classification
                # -------------------------------------------------

                if not has_attendance:

                    summary["wards_no_attendance"] += 1

                elif (
                    ward_average is not None
                    and ward_average > 90
                ):

                    summary["wards_above_90"] += 1

                elif (
                    ward_average is not None
                    and ward_average >= 80
                ):

                    summary["wards_80_to_90"] += 1

                else:

                    summary["wards_below_80"] += 1

                # =================================================
                # CONTINUOUS LOW ATTENDANCE
                #
                # Default -> LAST 3 DAYS
                # Filter -> ENTIRE SELECTED RANGE
                #
                # A ward is included when the COMPLETE effective
                # date range has attendance below 80%.
                #
                # Default:
                #   3 days -> all 3 days must be below 80%
                #
                # Custom:
                #   2 days -> both days must be below 80%
                #   5 days -> all 5 days must be below 80%
                # =================================================

                low_streak = 0
                streak_start = None
                streak_end = None

                for selected_date in low_attendance_dates:

                    daily_present = 0
                    daily_expected = 0

                    for shift in shift_rows:

                        shift_id = shift["shift_id"]

                        for worker_id in worker_ids:

                            if is_worker_on_leave(
                                worker_id,
                                shift_id,
                                selected_date
                            ):
                                continue

                            daily_expected += 1

                            if (
                                worker_id,
                                shift_id,
                                selected_date
                            ) in attendance_set:

                                daily_present += 1

                    # No expected workers:
                    # reset the continuous streak.
                    if daily_expected == 0:

                        low_streak = 0
                        streak_start = None
                        streak_end = None

                        continue

                    daily_percentage = (
                        daily_present / daily_expected
                    ) * 100

                    if daily_percentage < 80:

                        low_streak += 1

                        if low_streak == 1:
                            streak_start = selected_date

                        streak_end = selected_date

                        # IMPORTANT:
                        # Do NOT break here.
                        #
                        # When a date filter is applied, we need
                        # to check the ENTIRE selected range.
                        #
                        # Example:
                        # Sep 1 - Sep 10
                        # We must check all 10 days.

                    else:

                        low_streak = 0
                        streak_start = None
                        streak_end = None

                # -------------------------------------------------
                # Add continuous low attendance ward
                # -------------------------------------------------

                if low_streak >= required_low_streak:

                    supervisor = supervisor_by_ward.get(
                        ward_code
                    )

                    continuous_low_attendance.append(
                        {
                            "zone_code": ward_row["zone_code"],
                            "zone_name": ward_row["zone_name"],
                            "ward_code": ward_row["ward_code"],
                            "ward_name": ward_row["ward_name"],
                            "supervisor_id": (
                                supervisor["supervisor_id"]
                                if supervisor
                                else None
                            ),
                            "supervisor_name": (
                                supervisor["supervisor_name"]
                                if supervisor
                                else None
                            ),
                            "continuous_low_attendance_from": (
                                streak_start
                            ),
                            "continuous_low_attendance_to": (
                                streak_end
                            )
                        }
                    )

                # -------------------------------------------------
                # Ward response
                # -------------------------------------------------

                zones_data[zone_code]["wards"].append(
                    {
                        "ward_code": ward_row["ward_code"],
                        "ward_name": ward_row["ward_name"],
                        "supervisor_id": (
                            supervisor_by_ward.get(
                                ward_code,
                                {}
                            ).get("supervisor_id")
                        ),
                        "supervisor_name": (
                            supervisor_by_ward.get(
                                ward_code,
                                {}
                            ).get("supervisor_name")
                        ),
                        "average_attendance_percentage": ward_average,
                        "total_present": total_present,
                        "total_expected": total_expected,
                        "shifts": shift_reports
                    }
                )

            # =====================================================
            # 15. FINAL RESPONSE
            # =====================================================

            return {
                "from_date": from_date,
                "to_date": to_date,
                "summary": summary,
                "continuous_low_attendance": continuous_low_attendance,
                "zones": list(zones_data.values())
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to fetch ward attendance report: {str(e)}")

class AttendanceReportRequest(BaseModel):
    email: str
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    zone_codes: Optional[List[str]] = None
    ward_codes: Optional[List[str]] = None
    format: Literal["pdf", "csv"] = "pdf"


@admin_router.post("/attendance-report")
async def generate_attendance_report(
    request: AttendanceReportRequest,
    api_key=Depends(get_api_key)
):
    report_id = None

    try:
        # ---------------------------------------------------------
        # 1. Resolve dates
        # ---------------------------------------------------------
        today = datetime.now(ist_timezone).date()

        if request.date_from is None and request.date_to is None:
            date_from = today
            date_to = today

        elif request.date_from is not None and request.date_to is None:
            date_from = request.date_from
            date_to = request.date_from

        elif request.date_from is None and request.date_to is not None:
            date_from = request.date_to
            date_to = request.date_to

        else:
            date_from = request.date_from
            date_to = request.date_to

        if date_from > date_to:
            raise HTTPException(
                status_code=400,
                detail="date_from cannot be greater than date_to"
            )

        # ---------------------------------------------------------
        # 2. Fetch requesting admin
        # ---------------------------------------------------------
        with engine.begin() as conn:

            admin_user = conn.execute(
                text("""
                    SELECT
                        admin_id,
                        full_name,
                        email,
                        role,
                        status
                    FROM admin_users
                    WHERE email = :email
                    LIMIT 1
                """),
                {
                    "email": request.email
                }
            ).mappings().fetchone()

            if not admin_user:
                raise HTTPException(
                    status_code=404,
                    detail="Admin user not found"
                )

            if admin_user["status"].lower()!="active":
                raise HTTPException(
                    status_code=403,
                    detail="Admin user is inactive"
                )

            allowed_roles = {"IT admin","Department Head","Zonal In-Charge","Sanitary Inspector"}

            if admin_user["role"] not in allowed_roles:
                raise HTTPException(status_code=403,detail="You are not authorized to generate attendance reports")

            # -----------------------------------------------------
            # 3. Build dynamic zone / ward filters
            # -----------------------------------------------------
            conditions = []
            params = {"date_from": date_from,"date_to": date_to}

            if request.zone_codes:
                zone_placeholders = []

                for index, zone_code in enumerate(request.zone_codes):
                    param_name = f"zone_code_{index}"

                    zone_placeholders.append(
                        f":{param_name}"
                    )

                    params[param_name] = zone_code

                conditions.append(
                    f"z.zone_code IN ({', '.join(zone_placeholders)})"
                )

            if request.ward_codes:
                ward_placeholders = []

                for index, ward_code in enumerate(request.ward_codes):
                    param_name = f"ward_code_{index}"

                    ward_placeholders.append(
                        f":{param_name}"
                    )

                    params[param_name] = ward_code

                conditions.append(
                    f"wd.ward_code IN ({', '.join(ward_placeholders)})"
                )

            worker_scope_where = ""

            if conditions:
                worker_scope_where = (
                    "AND " + " AND ".join(conditions)
                )

            # -----------------------------------------------------
            # 4. Insert report request
            #
            # zone_codes / ward_codes are JSON columns
            # -----------------------------------------------------
            report_result = conn.execute(
                text("""
                    INSERT INTO report_requests (
                        requested_by,
                        report_type,
                        zone_codes,
                        ward_codes,
                        date_from,
                        date_to,
                        format,
                        status,
                        file_url,
                        created_at
                    )
                    VALUES (
                        :requested_by,
                        :report_type,
                        :zone_codes,
                        :ward_codes,
                        :date_from,
                        :date_to,
                        :format,
                        :status,
                        NULL,
                        :created_at
                    )
                """),
                {
                    "requested_by": admin_user["admin_id"],
                    "report_type": "attendance_records",
                    "zone_codes": (
                        json.dumps(request.zone_codes)
                        if request.zone_codes
                        else None
                    ),
                    "ward_codes": (
                        json.dumps(request.ward_codes)
                        if request.ward_codes
                        else None
                    ),
                    "date_from": date_from,
                    "date_to": date_to,
                    "format": request.format,
                    "status": "Processing",
                    "created_at": datetime.now(ist_timezone)
                }
            )

            report_id = report_result.lastrowid

            # -----------------------------------------------------
            # 5. Fetch ALL workers in selected zone/ward scope
            #
            # This is important because workers without attendance
            # must still appear as Absent / Not Marked.
            # -----------------------------------------------------
            workers = conn.execute(
                text(f"""
                    SELECT
                        w.worker_id,
                        w.full_name AS worker_name,

                        wd.ward_code,
                        wd.ward_name,

                        z.zone_code,
                        z.zone_name,

                        w.supervisor_id,
                        supervisor.full_name AS supervisor_name

                    FROM workers w

                    INNER JOIN wards wd
                        ON wd.ward_code = w.ward_code

                    INNER JOIN zones z
                        ON z.zone_code = wd.zone_code

                    LEFT JOIN admin_users supervisor
                        ON supervisor.admin_id = w.supervisor_id

                    WHERE 1 = 1
                    {worker_scope_where}

                    ORDER BY
                        z.zone_name,
                        wd.ward_name,
                        w.full_name
                """),
                params
            ).mappings().all()

            # -----------------------------------------------------
            # 6. Fetch attendance records
            # -----------------------------------------------------
            attendance_rows = conn.execute(
                text(f"""
                    SELECT
                        ar.attendance_id,
                        ar.worker_id,

                        w.full_name AS worker_name,

                        wd.ward_code,
                        wd.ward_name,

                        z.zone_code,
                        z.zone_name,

                        ar.supervisor_id,
                        supervisor.full_name AS supervisor_name,

                        ar.shift_id,
                        ar.attendance_date,
                        ar.captured_photo_url,
                        ar.face_match_score,
                        ar.face_match_status,
                        ar.geofencing_data,
                        ar.captured_at

                    FROM attendance_records ar

                    INNER JOIN workers w
                        ON w.worker_id = ar.worker_id

                    INNER JOIN wards wd
                        ON wd.ward_code = w.ward_code

                    INNER JOIN zones z
                        ON z.zone_code = wd.zone_code

                    LEFT JOIN admin_users supervisor
                        ON supervisor.admin_id = ar.supervisor_id

                    WHERE ar.attendance_date
                          BETWEEN :date_from AND :date_to

                    {worker_scope_where}

                    ORDER BY
                        z.zone_name,
                        wd.ward_name,
                        ar.attendance_date,
                        w.full_name,
                        ar.shift_id,
                        ar.attendance_id
                """),
                params
            ).mappings().all()

            # -----------------------------------------------------
            # 7. Fetch shift timings
            # -----------------------------------------------------
            shift_rows = conn.execute(
                text("""
                    SELECT
                        shift_id,
                        start_time,
                        end_time
                    FROM shift_master
                    WHERE shift_id IN (1, 2)
                """)
            ).mappings().all()

            shift_timings = {}

            for shift in shift_rows:
                shift_timings[shift["shift_id"]] = {
                    "start_time": shift["start_time"],
                    "end_time": shift["end_time"]
                }

            # -----------------------------------------------------
            # 8. Fetch leaves overlapping the report date range
            #
            # Example:
            # leave start_date = 2026-09-01
            # leave end_date   = 2026-09-05
            #
            # It applies to every report date from Sep 1 to Sep 5.
            # -----------------------------------------------------
            leave_rows = conn.execute(
                text("""
                    SELECT
                        worker_id,
                        start_date,
                        end_date,
                        status
                    FROM leaves
                    WHERE start_date <= :date_to
                      AND end_date >= :date_from
                      AND status = 'Approved'
                """),
                {
                    "date_from": date_from,
                    "date_to": date_to
                }
            ).mappings().all()

        # =========================================================
        # 9. Helper functions
        # =========================================================

        def normalize_date(value):
            if value is None:
                return None

            if isinstance(value, datetime):
                return value.date()

            return value

        def normalize_time(value):
            if value is None:
                return None

            if isinstance(value, datetime):
                return value.time()

            # MySQL TIME can be returned as datetime.timedelta
            if isinstance(value, timedelta):
                total_seconds = int(value.total_seconds())

                hours = (total_seconds // 3600) % 24
                minutes = (total_seconds % 3600) // 60
                seconds = total_seconds % 60

                from datetime import time
                return time(
                    hour=hours,
                    minute=minutes,
                    second=seconds
                )

            return value


        def is_shift_active(
            shift_id: int,
            attendance_date: date
        ) -> bool:

            shift = shift_timings.get(shift_id)

            if not shift:
                return False

            # Shift is considered active only for today's date
            if attendance_date != today:
                return False

            start_time = normalize_time(
                shift["start_time"]
            )

            end_time = normalize_time(
                shift["end_time"]
            )

            if not start_time or not end_time:
                return False

            current_time = datetime.now(
                ist_timezone
            ).time()

            return (
                start_time <= current_time <= end_time
            )

        # =========================================================
        # 10. Build leave date lookup
        # =========================================================
        #
        # Key:
        #     (worker_id, date)
        #
        # Example:
        # leave 1 Sep -> 5 Sep
        #
        # creates:
        #     (worker_id, 1 Sep)
        #     (worker_id, 2 Sep)
        #     ...
        #     (worker_id, 5 Sep)
        #
        leave_dates = set()

        for leave in leave_rows:

            leave_start = normalize_date(
                leave["start_date"]
            )

            leave_end = normalize_date(
                leave["end_date"]
            )

            if not leave_start or not leave_end:
                continue

            current_date = max(
                leave_start,
                date_from
            )

            final_date = min(
                leave_end,
                date_to
            )

            while current_date <= final_date:

                leave_dates.add(
                    (
                        leave["worker_id"],
                        current_date
                    )
                )

                current_date += timedelta(days=1)

        # =========================================================
        # 11. Build attendance lookup
        # =========================================================
        #
        # Key:
        #     (worker_id, attendance_date)
        #
        # Value:
        #     shift 1 / shift 2 attendance
        # =========================================================

        # =========================================================
        # 11. Build attendance lookup
        # =========================================================

        attendance_lookup = {}

        for row in attendance_rows:

            attendance_date = normalize_date(
                row["attendance_date"]
            )

            key = (
                row["worker_id"],
                attendance_date
            )

            if key not in attendance_lookup:
                attendance_lookup[key] = {
                    "shift_1": None,
                    "shift_2": None,

                    "shift_1_record": None,
                    "shift_2_record": None
                }

            if row["shift_id"] == 1:

                attendance_lookup[key]["shift_1"] = "Present"

                attendance_lookup[key]["shift_1_record"] = row

            elif row["shift_id"] == 2:

                attendance_lookup[key]["shift_2"] = "Present"

                attendance_lookup[key]["shift_2_record"] = row

        # =========================================================
        # 12. Generate one report row per worker per date
        # =========================================================

        report_rows = []

        current_date = date_from

        while current_date <= date_to:

            for worker in workers:

                worker_id = worker["worker_id"]

                key = (
                    worker_id,
                    current_date
                )

                attendance = attendance_lookup.get(
                    key,
                    {
                        "shift_1": None,
                        "shift_2": None,
                        "shift_1_record": None,
                        "shift_2_record": None
                    }
                )

                # -------------------------------------------------
                # Shift 1 status
                # -------------------------------------------------

                if attendance["shift_1"] == "Present":

                    shift_1_status = "Present"

                elif key in leave_dates:

                    shift_1_status = "On Leave"

                elif is_shift_active(
                    1,
                    current_date
                ):

                    shift_1_status = "Not Marked"

                else:

                    shift_1_status = "Absent"

                # -------------------------------------------------
                # Shift 2 status
                # -------------------------------------------------

                if attendance["shift_2"] == "Present":

                    shift_2_status = "Present"

                elif key in leave_dates:

                    shift_2_status = "On Leave"

                elif is_shift_active(
                    2,
                    current_date
                ):

                    shift_2_status = "Not Marked"

                else:

                    shift_2_status = "Absent"

                # -------------------------------------------------
                # Shift 1 attendance details
                # -------------------------------------------------

                shift_1_record = attendance["shift_1_record"]

                # -------------------------------------------------
                # Shift 2 attendance details
                # -------------------------------------------------

                shift_2_record = attendance["shift_2_record"]

                report_rows.append({
                    "attendance_date": current_date,

                    "worker_id": worker_id,
                    "worker_name": worker["worker_name"],
                    "ward_code": worker["ward_code"],
                    "ward_name": worker["ward_name"],
                    "zone_code": worker["zone_code"],
                    "zone_name": worker["zone_name"],

                    "supervisor_id": worker["supervisor_id"],
                    "supervisor_name": worker["supervisor_name"],

                    # Shift status
                    "shift_1": shift_1_status,
                    "shift_2": shift_2_status,

                    # Shift 1 details
                    "shift_1_photo_url": (
                        shift_1_record["captured_photo_url"]
                        if shift_1_record
                        else None
                    ),

                    "shift_1_face_score": (
                        shift_1_record["face_match_score"]
                        if shift_1_record
                        else None
                    ),

                    "shift_1_face_status": (
                        shift_1_record["face_match_status"]
                        if shift_1_record
                        else None
                    ),

                    "shift_1_geofencing_data": (
                        shift_1_record["geofencing_data"]
                        if shift_1_record
                        else None
                    ),

                    "shift_1_captured_at": (
                        shift_1_record["captured_at"]
                        if shift_1_record
                        else None
                    ),

                    # Shift 2 details
                    "shift_2_photo_url": (
                        shift_2_record["captured_photo_url"]
                        if shift_2_record
                        else None
                    ),

                    "shift_2_face_score": (
                        shift_2_record["face_match_score"]
                        if shift_2_record
                        else None
                    ),

                    "shift_2_face_status": (
                        shift_2_record["face_match_status"]
                        if shift_2_record
                        else None
                    ),

                    "shift_2_geofencing_data": (
                        shift_2_record["geofencing_data"]
                        if shift_2_record
                        else None
                    ),

                    "shift_2_captured_at": (
                        shift_2_record["captured_at"]
                        if shift_2_record
                        else None
                    )
                })

            current_date += timedelta(days=1)

        # ---------------------------------------------------------
        # 13. Sort final report
        # ---------------------------------------------------------
        report_rows.sort(
            key=lambda x: (
                x["zone_name"] or "",
                x["ward_name"] or "",
                x["attendance_date"],
                x["worker_name"] or ""
            )
        )

        # =========================================================
        # 14. Generate file
        # =========================================================

        filename = (
            f"attendance_report_"
            f"{datetime.now(ist_timezone).strftime('%Y%m%d_%H%M%S')}_"
            f"{uuid.uuid4().hex[:8]}."
            f"{request.format}"
        )

        if request.format == "csv":

            file_buffer = BytesIO()

            csv_text_buffer = StringIO()

            writer = csv.writer(csv_text_buffer)

            writer.writerow([
                "Attendance Date",
                "Worker Name",
                "Ward Code",
                "Ward Name",
                "Zone Code",
                "Zone Name",
                "Supervisor",

                "Shift 1",
                "Shift 1 Photo URL",
                "Shift 1 Face Score",
                "Shift 1 Face Status",
                "Shift 1 Geofencing Data",
                "Shift 1 Captured At",

                "Shift 2",
                "Shift 2 Photo URL",
                "Shift 2 Face Score",
                "Shift 2 Face Status",
                "Shift 2 Geofencing Data",
                "Shift 2 Captured At"
            ])

            for row in report_rows:

                writer.writerow([
                    row["attendance_date"],
                    row["worker_name"],
                    row["ward_code"],
                    row["ward_name"],
                    row["zone_code"],
                    row["zone_name"],
                    row["supervisor_name"],

                    # Shift 1
                    row["shift_1"],
                    row["shift_1_photo_url"],
                    row["shift_1_face_score"],
                    row["shift_1_face_status"],
                    row["shift_1_geofencing_data"],
                    row["shift_1_captured_at"],

                    # Shift 2
                    row["shift_2"],
                    row["shift_2_photo_url"],
                    row["shift_2_face_score"],
                    row["shift_2_face_status"],
                    row["shift_2_geofencing_data"],
                    row["shift_2_captured_at"]
                ])

            # Convert CSV string into bytes
            file_buffer.write(
                csv_text_buffer.getvalue().encode("utf-8")
            )

            file_buffer.seek(0)

            content_type = "text/csv"

        else:

            file_buffer = BytesIO()

            document = SimpleDocTemplate(
                file_buffer,
                pagesize=landscape(A2),
                rightMargin=8 * mm,
                leftMargin=8 * mm,
                topMargin=8 * mm,
                bottomMargin=8 * mm
            )

            styles = getSampleStyleSheet()

            title_style = ParagraphStyle(
                "AttendanceTitle",
                parent=styles["Title"],
                fontName="Helvetica-Bold",
                fontSize=16,
                leading=18,
                alignment=1,
                spaceAfter=10
            )

            header_style = ParagraphStyle(
                "AttendanceHeader",
                fontName="Helvetica-Bold",
                fontSize=9,
                leading=10,
                alignment=1,
                textColor=colors.white
            )

            cell_style = ParagraphStyle(
                "AttendanceCell",
                fontName="Helvetica",
                fontSize=8,
                leading=9,
                alignment=1,
                spaceAfter=0,
                spaceBefore=0
            )

            left_cell_style = ParagraphStyle(
                "AttendanceLeftCell",
                fontName="Helvetica",
                fontSize=8,
                leading=9,
                alignment=0,
                spaceAfter=0,
                spaceBefore=0
            )

            elements = []

            elements.append(
                Paragraph(
                    "Attendance Report",
                    title_style
                )
            )

            elements.append(
                Paragraph(
                    f"Date From: {date_from} &nbsp;&nbsp;&nbsp; "
                    f"Date To: {date_to}",
                    cell_style
                )
            )

            elements.append(
                Spacer(1, 8)
            )

            headers = [
                "Attendance Date",
                "Worker Name",
                "Ward Code",
                "Ward Name",
                "Zone Code",
                "Zone Name",
                "Supervisor",

                "Shift 1",
                "Shift 1 Photo URL",
                "Shift 1 Face Score",
                "Shift 1 Face Status",
                "Shift 1 Geofencing Data",
                "Shift 1 Captured At",

                "Shift 2",
                "Shift 2 Photo URL",
                "Shift 2 Face Score",
                "Shift 2 Face Status",
                "Shift 2 Geofencing Data",
                "Shift 2 Captured At"
            ]

            table_data = [
                [
                    Paragraph(
                        header,
                        header_style
                    )
                    for header in headers
                ]
            ]

            for row in report_rows:

                table_data.append([
                    Paragraph(
                        str(row["attendance_date"]),
                        cell_style
                    ),

                    Paragraph(
                        str(row["worker_name"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["ward_code"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["ward_name"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["zone_code"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["zone_name"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["supervisor_name"] or ""),
                        left_cell_style
                    ),

                    # Shift 1
                    Paragraph(
                        str(row["shift_1"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["shift_1_photo_url"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["shift_1_face_score"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["shift_1_face_status"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["shift_1_geofencing_data"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["shift_1_captured_at"] or ""),
                        cell_style
                    ),

                    # Shift 2
                    Paragraph(
                        str(row["shift_2"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["shift_2_photo_url"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["shift_2_face_score"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["shift_2_face_status"] or ""),
                        cell_style
                    ),

                    Paragraph(
                        str(row["shift_2_geofencing_data"] or ""),
                        left_cell_style
                    ),

                    Paragraph(
                        str(row["shift_2_captured_at"] or ""),
                        cell_style
                    )
                ])

            if not report_rows:

                table_data.append([
                    Paragraph(
                        "No attendance records found.",
                        cell_style
                    )
                ] + [
                    Paragraph("", cell_style)
                    for _ in range(len(headers) - 1)
                ])

            # -----------------------------------------------------
            # A3 landscape usable width:
            #
            # A3 width = 420 mm
            # margins = 16 mm
            # usable = 404 mm
            # -----------------------------------------------------
            col_widths = [
                24 * mm,   # Attendance Date
                32 * mm,   # Worker Name
                18 * mm,   # Ward Code
                28 * mm,   # Ward Name
                18 * mm,   # Zone Code
                28 * mm,   # Zone Name
                32 * mm,   # Supervisor

                20 * mm,   # Shift 1
                35 * mm,   # Shift 1 Photo URL
                18 * mm,   # Shift 1 Face Score
                24 * mm,   # Shift 1 Face Status
                35 * mm,   # Shift 1 Geofencing
                28 * mm,   # Shift 1 Captured At

                20 * mm,   # Shift 2
                35 * mm,   # Shift 2 Photo URL
                18 * mm,   # Shift 2 Face Score
                24 * mm,   # Shift 2 Face Status
                35 * mm,   # Shift 2 Geofencing
                28 * mm    # Shift 2 Captured At
            ]

            table = Table(
                table_data,
                colWidths=col_widths,
                repeatRows=1,
                splitByRow=1,
                hAlign="CENTER"
            )

            table.setStyle(
                TableStyle([
                    (
                        "BACKGROUND",
                        (0, 0),
                        (-1, 0),
                        colors.HexColor("#1F4E78")
                    ),

                    (
                        "TEXTCOLOR",
                        (0, 0),
                        (-1, 0),
                        colors.white
                    ),

                    (
                        "FONTNAME",
                        (0, 0),
                        (-1, 0),
                        "Helvetica-Bold"
                    ),

                    (
                        "VALIGN",
                        (0, 0),
                        (-1, -1),
                        "MIDDLE"
                    ),

                    (
                        "ALIGN",
                        (0, 0),
                        (-1, -1),
                        "CENTER"
                    ),

                    (
                        "GRID",
                        (0, 0),
                        (-1, -1),
                        0.5,
                        colors.black
                    ),

                    (
                        "LEFTPADDING",
                        (0, 0),
                        (-1, -1),
                        4
                    ),

                    (
                        "RIGHTPADDING",
                        (0, 0),
                        (-1, -1),
                        4
                    ),

                    (
                        "TOPPADDING",
                        (0, 0),
                        (-1, -1),
                        5
                    ),

                    (
                        "BOTTOMPADDING",
                        (0, 0),
                        (-1, -1),
                        5
                    )
                ])
            )

            elements.append(table)

            document.build(elements)

            file_buffer.seek(0)

            content_type = "application/pdf"

        # =========================================================
        # 15. Upload to Firebase Storage
        # =========================================================

        bucket = storage.bucket(
            "project-331083a5-d3a3-42fa-ab2.firebasestorage.app",
            app=firebase_admin.get_app("ats")
        )

        storage_path = f"reports/attendance/{filename}"

        blob = bucket.blob(storage_path)

        file_buffer.seek(0)

        blob.upload_from_file(
            file_buffer,
            content_type=content_type
        )

        download_url = (
            f"https://storage.googleapis.com/"
            f"{bucket.name}/{storage_path}"
        )

        # =========================================================
        # 16. Update report request
        # =========================================================

        with engine.begin() as conn:

            conn.execute(
                text("""
                    UPDATE report_requests
                    SET
                        status = :status,
                        file_url = :file_url,
                        completed_at = :completed_at
                    WHERE report_id = :report_id
                """),
                {
                    "status": "Completed",
                    "file_url": download_url,
                    "completed_at": datetime.now(ist_timezone),
                    "report_id": report_id
                }
            )

        return {
            "message": "Attendance report generated successfully",
            "report_id": report_id,
            "status": "Completed",
            "file_url": download_url
        }

    except HTTPException:
        raise

    except Exception as e:

        if report_id:

            try:
                with engine.begin() as conn:

                    conn.execute(
                        text("""
                            UPDATE report_requests
                            SET
                                status = :status,
                                completed_at = :completed_at
                            WHERE report_id = :report_id
                        """),
                        {
                            "status": "Failed",
                            "completed_at": datetime.now(
                                ist_timezone
                            ),
                            "report_id": report_id
                        }
                    )

            except Exception:
                pass

        raise HTTPException(
            status_code=500,
            detail=f"Failed to generate attendance report: {str(e)}"
        )

class RecentAttendanceReportsRequest(BaseModel):
    email: str

@admin_router.post("/recent-attendance-reports")
async def get_recent_attendance_reports(
    request: RecentAttendanceReportsRequest,
    api_key=Depends(get_api_key)
):
    try:
        with engine.begin() as conn:

            # -----------------------------------------------------
            # 1. Check admin user
            # -----------------------------------------------------
            admin_user = conn.execute(
                text("""
                    SELECT
                        admin_id,
                        full_name,
                        email,
                        role,
                        status
                    FROM admin_users
                    WHERE email = :email
                    LIMIT 1
                """),
                {
                    "email": request.email
                }
            ).mappings().fetchone()

            if not admin_user:
                raise HTTPException(
                    status_code=404,
                    detail="Admin user not found"
                )

            if admin_user["status"].lower() != "active":
                raise HTTPException(
                    status_code=403,
                    detail="Admin user is inactive"
                )

            allowed_roles = {"IT admin","Department Head","Zonal In-Charge","Sanitary Inspector"}

            if admin_user["role"] not in allowed_roles:
                raise HTTPException(status_code=403,detail="You are not authorized to view attendance reports")

            # -----------------------------------------------------
            # 2. Fetch latest 5 completed reports
            # -----------------------------------------------------
            report_rows = conn.execute(
                text("""
                    SELECT
                        report_id,
                        report_type,
                        zone_codes,
                        ward_codes,
                        date_from,
                        date_to,
                        format,
                        status,
                        file_url,
                        completed_at
                    FROM report_requests
                    WHERE requested_by = :admin_id
                      AND status = 'Completed'
                      AND file_url IS NOT NULL
                    ORDER BY completed_at DESC
                    LIMIT 5
                """),
                {
                    "admin_id": admin_user["admin_id"]
                }
            ).mappings().all()

        # ---------------------------------------------------------
        # 3. Build response
        # ---------------------------------------------------------
        reports = []

        for report in report_rows:

            # -----------------------------------------------------
            # Zone scope
            #
            # NULL / empty = All Zones
            # JSON array = selected zones
            # -----------------------------------------------------
            zone_codes = report["zone_codes"]

            if zone_codes:
                if isinstance(zone_codes, str):
                    zone_codes = json.loads(zone_codes)

                zone_scope = zone_codes if zone_codes else "All Zones"
            else:
                zone_scope = "All Zones"

            # -----------------------------------------------------
            # Ward scope
            #
            # NULL / empty = All Wards
            # JSON array = selected wards
            # -----------------------------------------------------
            ward_codes = report["ward_codes"]

            if ward_codes:
                if isinstance(ward_codes, str):
                    ward_codes = json.loads(ward_codes)

                ward_scope = ward_codes if ward_codes else "All Wards"
            else:
                ward_scope = "All Wards"

            reports.append({
                "report_id": report["report_id"],

                "date_range": {
                    "from": report["date_from"],
                    "to": report["date_to"]
                },

                "scope": {
                    "zones": zone_scope,
                    "wards": ward_scope
                },

                "generated_at": report["completed_at"],
                "format": report["format"],
                "file_url": report["file_url"]
            })

        # ---------------------------------------------------------
        # 4. Response
        # ---------------------------------------------------------
        return {"reports": reports}

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to fetch recent attendance reports: {str(e)}")

class ZoneWardListRequest(BaseModel):
    email: str
    zone_code: Optional[int] = None

@admin_router.post("/get-zone-ward-list")
async def get_zone_ward_list(
    request: ZoneWardListRequest,
    api_key=Depends(get_api_key)
):
    try:
        with engine.connect() as conn:

            # =========================================================
            # 1. FETCH ADMIN USER
            # =========================================================

            admin_query = text("""
                SELECT
                    admin_id,
                    role,
                    scope,
                    status
                FROM admin_users
                WHERE email = :email
                LIMIT 1
            """)

            admin = conn.execute(
                admin_query,
                {"email": request.email}
            ).mappings().first()

            if not admin:
                raise HTTPException(
                    status_code=404,
                    detail="Admin user not found."
                )

            if str(admin["status"]).lower() != "active":
                raise HTTPException(
                    status_code=403,
                    detail="Admin user is inactive."
                )

            role = admin["role"]

            scope = admin["scope"] or {}

            if isinstance(scope, str):
                scope = json.loads(scope)

            # =========================================================
            # 2. BUILD ACCESS CONDITION
            # =========================================================

            zone_condition = ""
            zone_params = {}

            # =========================================================
            # IT ADMIN / DEPARTMENT HEAD
            # Full access
            # =========================================================

            if role in ("IT admin", "Department Head"):

                if request.zone_code is not None:

                    zone_condition = """
                        AND z.zone_code = :zone_code
                    """

                    zone_params["zone_code"] = request.zone_code

            # =========================================================
            # ZONAL IN-CHARGE
            # Zone-level access
            # =========================================================

            elif role == "Zonal In-Charge":

                assigned_zone_codes = scope.get("zone_codes", [])

                if (
                    not isinstance(assigned_zone_codes, list)
                    or not assigned_zone_codes
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="No zone codes assigned to this Zonal In-Charge."
                    )

                if request.zone_code is not None:

                    if request.zone_code not in assigned_zone_codes:
                        raise HTTPException(
                            status_code=403,
                            detail="You do not have access to this zone."
                        )

                    zone_condition = """
                        AND z.zone_code = :zone_code
                    """

                    zone_params["zone_code"] = request.zone_code

                else:

                    zone_placeholders = []

                    for index, zone_code in enumerate(
                        assigned_zone_codes
                    ):
                        placeholder = f"scope_zone_code_{index}"

                        zone_placeholders.append(
                            f":{placeholder}"
                        )

                        zone_params[placeholder] = zone_code

                    zone_condition = f"""
                        AND z.zone_code IN (
                            {", ".join(zone_placeholders)}
                        )
                    """

            # =========================================================
            # SANITARY INSPECTOR
            # Ward-level access ONLY
            # =========================================================

            elif role == "Sanitary Inspector":

                assigned_ward_codes = scope.get("ward_codes", [])

                if (
                    not isinstance(assigned_ward_codes, list)
                    or not assigned_ward_codes
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="No ward codes assigned to this Sanitary Inspector."
                    )

                ward_placeholders = []

                for index, ward_code in enumerate(
                    assigned_ward_codes
                ):
                    placeholder = f"scope_ward_code_{index}"

                    ward_placeholders.append(
                        f":{placeholder}"
                    )

                    zone_params[placeholder] = int(ward_code)

                # Only ward-level filtering
                zone_condition = f"""
                    AND w.ward_code IN (
                        {", ".join(ward_placeholders)}
                    )
                """

            # =========================================================
            # OTHER ROLES
            # =========================================================

            else:
                raise HTTPException(
                    status_code=403,
                    detail="This role is not allowed to access zone/ward data."
                )

            # =========================================================
            # 3. SANITARY INSPECTOR
            # RETURN ONLY WARD DATA
            # =========================================================

            if role == "Sanitary Inspector":

                wards_query = text(f"""
                    SELECT
                        w.ward_code,
                        w.ward_name
                    FROM wards w
                    WHERE 1 = 1
                    {zone_condition}
                    ORDER BY w.ward_name
                """)

                rows = conn.execute(
                    wards_query,
                    zone_params
                ).mappings().fetchall()

                return {
                    "data": [
                        {
                            "ward_code": row["ward_code"],
                            "ward_name": row["ward_name"]
                        }
                        for row in rows
                    ]
                }

            # =========================================================
            # 4. ZONE + WARD DATA
            # IT ADMIN / DEPARTMENT HEAD / ZONAL IN-CHARGE
            # =========================================================

            zones_wards_query = text(f"""
                SELECT
                    z.zone_code,
                    z.zone_name,
                    w.ward_code,
                    w.ward_name
                FROM zones z

                INNER JOIN wards w
                    ON w.zone_code = z.zone_code

                WHERE 1 = 1
                {zone_condition}

                ORDER BY
                    z.zone_name,
                    w.ward_name
            """)

            rows = conn.execute(
                zones_wards_query,
                zone_params
            ).mappings().fetchall()

            # =========================================================
            # 5. BUILD ZONE RESPONSE
            # =========================================================

            zones_data = {}

            for row in rows:

                zone_code = row["zone_code"]

                if zone_code not in zones_data:

                    zones_data[zone_code] = {
                        "zone_code": zone_code,
                        "zone_name": row["zone_name"],
                        "wards": []
                    }

                zones_data[zone_code]["wards"].append({
                    "ward_code": row["ward_code"],
                    "ward_name": row["ward_name"]
                })

            # =========================================================
            # 6. RETURN
            # =========================================================

            return {
                "data": list(zones_data.values())
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to fetch zone and ward list. {str(e)}")