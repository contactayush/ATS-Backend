import hashlib
from datetime import datetime, date,time, timedelta
from typing import Literal, Optional, Dict, Any
from fastapi import APIRouter, HTTPException, Depends
from fastapi.security.api_key import APIKey
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from core import *
import json


supervisor_router = APIRouter()


class ActiveShiftRequest(BaseModel):
    current_time: time

@supervisor_router.post("/active-shift")
async def get_active_shift(
    request: ActiveShiftRequest,
    api_key: APIKey = Depends(get_api_key)
):
    try:
        with engine.begin() as conn:

            shift = conn.execute(
                text("""SELECT shift_id,shift_name,start_time,end_time FROM shift_master WHERE is_active=1
                    AND :current_time>=start_time AND :current_time<end_time ORDER BY start_time LIMIT 1"""),
                {"current_time": request.current_time}).fetchone()

            if shift is None:
                return {"message": "No active shift found."}

            shift = shift._mapping

        return {
            "shift_id": shift["shift_id"],
            "shift_name": shift["shift_name"]
        }

    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to determine active shift: {str(e)}")

class CompleteSupervisorProfileRequest(BaseModel):
    email: str
    profile_photo_url: str
    full_name: str
    phone: str

@supervisor_router.post("/complete-profile")
async def complete_supervisor_profile(
    request: CompleteSupervisorProfileRequest,
    api_key: APIKey = Depends(get_api_key)
):
    current_time = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

    try:
        with engine.begin() as conn:
            result = conn.execute(
                text("""SELECT supervisor_id,profile_completed FROM supervisors WHERE email=:email LIMIT 1"""),{"email": request.email}).fetchone()

            if result is None:
                raise HTTPException(status_code=404,detail=f"No supervisor found with email {request.email}.")

            supervisor = result._mapping

            if supervisor["profile_completed"] == 1:
                raise HTTPException(status_code=400,detail="Supervisor profile is already completed.")

            conn.execute(
                text("""UPDATE supervisors SET profile_photo_url=:profile_photo_url,full_name=:full_name,phone=:phone,profile_completed=1,updated_at=:updated_at
                        WHERE supervisor_id=:supervisor_id"""),
                {
                    "profile_photo_url": request.profile_photo_url,
                    "full_name": request.full_name,
                    "phone": request.phone,
                    "updated_at": current_time,
                    "supervisor_id": supervisor["supervisor_id"]
                }
            )

        return {"message": "Profile completed successfully."}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to complete profile: {str(e)}"
        )

class SupervisorHomeRequest(BaseModel):
    supervisor_id: int
    shift_id: int

@supervisor_router.post("/supervisor-home")
async def supervisor_home(
    request: SupervisorHomeRequest,
    api_key: APIKey = Depends(get_api_key)
):
    current_date = datetime.now(ist_timezone).date()

    try:
        with engine.begin() as conn:
            supervisor = conn.execute(
                text("""SELECT s.supervisor_id,s.full_name,s.profile_photo_url,s.ward_code,w.ward_name,w.geofencing_data
                        FROM supervisors s
                        LEFT JOIN wards w ON w.ward_code=s.ward_code
                        WHERE s.supervisor_id=:supervisor_id LIMIT 1"""),
                {"supervisor_id": request.supervisor_id}
            ).fetchone()

            if supervisor is None:
                raise HTTPException(status_code=404,detail="Supervisor not found.")

            supervisor = supervisor._mapping

            if supervisor["ward_code"] is None:
                raise HTTPException(status_code=400,detail="No ward is assigned to this supervisor.")

            shift = conn.execute(
                text("""SELECT shift_id,shift_name,start_time,end_time
                        FROM shift_master
                        WHERE shift_id=:shift_id AND is_active=1 LIMIT 1"""),
                {"shift_id": request.shift_id}
            ).fetchone()

            if shift is None:
                raise HTTPException(status_code=404,detail="Active shift not found.")

            summary = conn.execute(
                text("""SELECT
                        COUNT(*) AS total_workers,

                        SUM(
                            CASE
                                WHEN EXISTS (
                                    SELECT 1
                                    FROM attendance_records a
                                    WHERE a.worker_id=w.worker_id
                                    AND a.attendance_date=:attendance_date
                                    AND a.shift_id=:shift_id
                                )
                                THEN 1
                                ELSE 0
                            END
                        ) AS present_count,

                        SUM(
                            CASE
                                WHEN NOT EXISTS (
                                    SELECT 1
                                    FROM attendance_records a
                                    WHERE a.worker_id=w.worker_id
                                    AND a.attendance_date=:attendance_date
                                    AND a.shift_id=:shift_id
                                )
                                AND EXISTS (
                                    SELECT 1
                                    FROM leaves l
                                    WHERE l.worker_id=w.worker_id
                                    AND l.status='Approved'
                                    AND l.start_date<=:attendance_date
                                    AND (
                                        l.end_date IS NULL
                                        OR l.end_date>=:attendance_date
                                    )
                                    AND (
                                        l.shift_id IS NULL
                                        OR l.shift_id=:shift_id
                                    )
                                )
                                THEN 1
                                ELSE 0
                            END
                        ) AS leave_count

                        FROM workers w
                        WHERE w.supervisor_id=:supervisor_id
                        AND w.ward_code=:ward_code
                        AND w.status='Active'"""),
                {
                    "supervisor_id": request.supervisor_id,
                    "ward_code": supervisor["ward_code"],
                    "shift_id": request.shift_id,
                    "attendance_date": current_date
                }
            ).fetchone()

            summary = summary._mapping

            total_workers = summary["total_workers"] or 0
            present_count = summary["present_count"] or 0
            leave_count = summary["leave_count"] or 0

            pending_count = (total_workers- present_count- leave_count)

        return {
            "supervisor": {
                "supervisor_id": supervisor["supervisor_id"],
                "full_name": supervisor["full_name"],
                "profile_photo_url": supervisor["profile_photo_url"],
                "ward_code": supervisor["ward_code"],
                "ward_name": supervisor["ward_name"],
                "geofencing_data": json.loads(supervisor["geofencing_data"])
            },
            "attendance": {
                "total_workers": total_workers,
                "present": present_count,
                "pending": pending_count,
                "on_leave": leave_count
            }
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to fetch supervisor home data: {str(e)}")

class SupervisorWorkersRequest(BaseModel):
    supervisor_id: int
    shift_id: int
    for_leave: int = 0

@supervisor_router.post("/supervisor-workers")
async def supervisor_workers(
    request: SupervisorWorkersRequest,
    api_key: APIKey = Depends(get_api_key)
):
    current_date = datetime.now(ist_timezone).date()
    current_time = datetime.now(ist_timezone).time()

    try:
        with engine.begin() as conn:
            supervisor = conn.execute(
                text("""SELECT supervisor_id,ward_code FROM supervisors WHERE supervisor_id=:supervisor_id LIMIT 1"""),{"supervisor_id": request.supervisor_id}).fetchone()

            if supervisor is None:
                raise HTTPException(status_code=404,detail="Supervisor not found.")

            supervisor = supervisor._mapping

            if request.for_leave == 1:

                workers = conn.execute(
                    text("""SELECT worker_id,full_name,designation FROM workers WHERE ward_code=:ward_code AND status='Active' ORDER BY full_name"""),
                    {"ward_code": supervisor["ward_code"]}).fetchall()

                return {
                    "workers": [
                        {
                            "worker_id": row._mapping["worker_id"],
                            "full_name": row._mapping["full_name"],
                            "designation": row._mapping["designation"]
                        }
                        for row in workers
                    ]
                }

            if supervisor["ward_code"] is None:
                raise HTTPException(status_code=400,detail="No ward is assigned to this supervisor.")

            shift = conn.execute(
                text("""
                    SELECT shift_id, start_time, end_time
                    FROM shift_master
                    WHERE shift_id=:shift_id
                    AND is_active=1
                    LIMIT 1
                """),
                {"shift_id": request.shift_id}
            ).fetchone()

            if shift is None:
                raise HTTPException(status_code=404, detail="Active shift not found.")

            shift = shift._mapping

            workers = conn.execute(
                text("""SELECT w.worker_id,w.full_name,w.designation,w.face_reference_photo_url,w.onboarding_completed,
                        CASE
                            WHEN EXISTS (
                                SELECT 1
                                FROM attendance_records a
                                WHERE a.worker_id=w.worker_id
                                AND a.attendance_date=:attendance_date
                                AND a.shift_id=:shift_id
                            ) THEN 'present'

                            WHEN EXISTS (
                                SELECT 1
                                FROM leaves l
                                WHERE l.worker_id=w.worker_id
                                AND l.status='Approved'
                                AND l.start_date<=:attendance_date
                                AND (
                                    l.end_date IS NULL
                                    OR l.end_date>=:attendance_date
                                )
                                AND (
                                    l.shift_id IS NULL
                                    OR l.shift_id=:shift_id
                                )
                            ) THEN 'on_leave'

                            WHEN :current_time >= :shift_end_time THEN 'absent'

                            ELSE 'pending'
                        END AS attendance_status
                        FROM workers w
                        WHERE w.supervisor_id=:supervisor_id
                        AND w.ward_code=:ward_code
                        AND w.status='Active'
                        ORDER BY w.worker_id"""),
                {
                    "supervisor_id": request.supervisor_id,
                    "ward_code": supervisor["ward_code"],
                    "shift_id": request.shift_id,
                    "attendance_date": current_date,
                    "current_time": current_time,
                    "shift_end_time": shift["end_time"]
                }
            ).fetchall()

        return {
            "workers": [
                {
                    "worker_id": row._mapping["worker_id"],
                    "full_name": row._mapping["full_name"],
                    "designation": row._mapping["designation"],
                    "face_reference_photo_url": row._mapping["face_reference_photo_url"],
                    "onboarding_completed": row._mapping["onboarding_completed"],
                    "attendance_status": row._mapping["attendance_status"]
                }
                for row in workers
            ]
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to fetch workers: {str(e)}")


class MarkAttendanceRequest(BaseModel):
    worker_id: int
    shift_id: int
    face_match_score: float
    captured_photo_url: Optional[str] = None
    face_match_status: str
    geofencing_data: Dict[str, Any]

@supervisor_router.post("/mark-attendance")
async def mark_attendance(
    request: MarkAttendanceRequest,
    api_key: APIKey = Depends(get_api_key)
):
    
    current_datetime = datetime.now(ist_timezone)
    current_time = current_datetime.strftime("%Y-%m-%d %H:%M:%S")
    current_date = current_datetime.date()

    try:
        with engine.begin() as conn:

            worker = conn.execute(
                text("""
                    SELECT
                        w.worker_id,
                        w.full_name,
                        w.ward_code,
                        w.zone_code,
                        w.supervisor_id,
                        w.status,
                        wd.ward_name
                    FROM workers w
                    LEFT JOIN wards wd
                        ON wd.ward_code = w.ward_code
                    WHERE w.worker_id = :worker_id
                    LIMIT 1
                """),
                {
                    "worker_id": request.worker_id
                }
            ).fetchone()

            if worker is None:
                raise HTTPException(status_code=404,detail="Worker not found.")

            worker = worker._mapping

            if worker["status"].lower() != "active":
                raise HTTPException(status_code=400,detail="Worker is not active.")

            if worker["ward_code"] is None:
                raise HTTPException(status_code=400,detail="No ward is assigned to this worker.")

            # Check if attendance is already marked
            existing_attendance = conn.execute(
                text("""
                    SELECT attendance_id
                    FROM attendance_records
                    WHERE worker_id = :worker_id
                    AND attendance_date = :attendance_date
                    AND shift_id = :shift_id
                    LIMIT 1
                """),
                {
                    "worker_id": request.worker_id,
                    "attendance_date": current_date,
                    "shift_id": request.shift_id
                }
            ).fetchone()

            if existing_attendance is not None:
                raise HTTPException(status_code=409,detail="Attendance is already marked for this worker.")

            shift = conn.execute(
                text("""
                    SELECT shift_id, shift_name, punctuality_time
                    FROM shift_master
                    WHERE shift_id = :shift_id
                    LIMIT 1
                """),{"shift_id": request.shift_id}).fetchone()

            if shift is None:
                raise HTTPException(status_code=400,detail="Invalid shift.")

            shift = shift._mapping

            punctuality_status = None

            if shift["punctuality_time"] is not None:
                current_time_only = current_datetime.time()

                punctuality_time = shift["punctuality_time"]

                if isinstance(punctuality_time, timedelta):
                    punctuality_time = (datetime.min + punctuality_time).time()

                if current_time_only > punctuality_time:
                    punctuality_status = "Late"
                else:
                    punctuality_status = "On-time"

            # Insert attendance
            result = conn.execute(
                text("""
                    INSERT INTO attendance_records(worker_id,ward_code,zone_code,supervisor_id,shift_id,attendance_date,captured_photo_url,
                    face_match_score,face_match_status,geofencing_data,punctuality_status,captured_at)
                    VALUES(:worker_id,:ward_code,:zone_code,:supervisor_id,:shift_id,:attendance_date,:captured_photo_url,:face_match_score,:face_match_status,:geofencing_data,:punctuality_status,:captured_at)
                """),
                {
                    "worker_id": request.worker_id,
                    "ward_code": worker["ward_code"],
                    "zone_code": worker["zone_code"],
                    "supervisor_id": worker["supervisor_id"],
                    "shift_id": request.shift_id,
                    "attendance_date": current_date,
                    "captured_photo_url": request.captured_photo_url,
                    "face_match_score": request.face_match_score,
                    "face_match_status": request.face_match_status,
                    "geofencing_data": json.dumps(request.geofencing_data),
                    "punctuality_status": punctuality_status,
                    "captured_at": current_time
                }
            )

            attendance_id = result.lastrowid

        return {
            "message": "Attendance marked successfully.",
            "attendance_id": attendance_id,
            "worker_id": worker["worker_id"],
            "worker_name": worker["full_name"],
            "ward_code": worker["ward_code"],
            "ward_name": worker["ward_name"],
            "zone_code": worker["zone_code"],
            "supervisor_id": worker["supervisor_id"],
            "shift_id": request.shift_id,
            "attendance_date": str(current_date),
            "face_match_score": request.face_match_score,
            "face_match_status": request.face_match_status,
            "captured_photo_url": request.captured_photo_url,
            "punctuality_status": punctuality_status,
            "captured_at": current_time
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to mark attendance: {str(e)}")

class AddWorkerRequest(BaseModel):
    full_name: str
    relation_name: str
    relation: Literal["Father", "Husband"]
    phone: Optional[str] = None
    gender: str
    date_of_birth: Optional[date] = None
    designation: str
    ward_code: int
    supervisor_id: int
    face_reference_photo_url: Optional[str] = None
    by_admin: int = 0

    @model_validator(mode="after")
    def validate_face_photo(self):

        if self.by_admin not in (0, 1):
            raise ValueError("by_admin must be either 0 or 1.")

        # Supervisor must provide face photo
        if self.by_admin == 0 and not self.face_reference_photo_url:
            raise ValueError("face_reference_photo_url is required when Endpoint is called by Supervisor.")

        return self

@supervisor_router.post("/add-worker")
async def add_worker(
    request: AddWorkerRequest,
    api_key: APIKey = Depends(get_api_key)
):
    current_time = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

    try:
        with engine.begin() as conn:

            # =====================================================
            # 1. FETCH WARD AND ZONE
            # =====================================================

            ward = conn.execute(
                text("""
                    SELECT
                        ward_code,
                        zone_code,
                        ward_name
                    FROM wards
                    WHERE ward_code = :ward_code
                      AND is_active = 1
                    LIMIT 1
                """),
                {
                    "ward_code": request.ward_code
                }
            ).mappings().fetchone()

            if ward is None:
                raise HTTPException(
                    status_code=404,
                    detail="Ward not found or inactive."
                )

            # =====================================================
            # 2. VALIDATE SUPERVISOR
            # =====================================================

            supervisor = conn.execute(
                text("""
                    SELECT
                        supervisor_id,
                        ward_code
                    FROM supervisors
                    WHERE supervisor_id = :supervisor_id
                      AND status = 'Active'
                    LIMIT 1
                """),
                {
                    "supervisor_id": request.supervisor_id
                }
            ).mappings().fetchone()

            if supervisor is None:
                raise HTTPException(
                    status_code=404,
                    detail="Supervisor not found or inactive."
                )

            # =====================================================
            # 3. MAKE SURE SUPERVISOR BELONGS TO SELECTED WARD
            # =====================================================

            if supervisor["ward_code"] != request.ward_code:
                raise HTTPException(status_code=400,detail="Supervisor is not assigned to the selected ward.")

            # =====================================================
            # 4. DETERMINE ONBOARDING STATUS
            # =====================================================

            if request.by_admin == 1:

                # IT Admin is adding the worker.
                # Face photo can be added later during onboarding.
                onboarding_completed = 0

            else:

                # Supervisor is adding the worker.
                # Face photo is mandatory.
                onboarding_completed = 1

            # =====================================================
            # 5. INSERT WORKER
            # =====================================================

            result = conn.execute(
                text("""
                    INSERT INTO workers(
                        full_name,
                        relation_name,
                        relation,
                        phone,
                        gender,
                        date_of_birth,
                        designation,
                        ward_code,
                        zone_code,
                        supervisor_id,
                        face_reference_photo_url,
                        onboarding_completed,
                        status,
                        created_at
                    )
                    VALUES(
                        :full_name,
                        :relation_name,
                        :relation,
                        :phone,
                        :gender,
                        :date_of_birth,
                        :designation,
                        :ward_code,
                        :zone_code,
                        :supervisor_id,
                        :face_reference_photo_url,
                        :onboarding_completed,
                        'Active',
                        :created_at
                    )
                """),
                {
                    "full_name": request.full_name,
                    "relation_name": request.relation_name,
                    "relation": request.relation,
                    "phone": request.phone,
                    "gender": request.gender,
                    "date_of_birth": request.date_of_birth,
                    "designation": request.designation,
                    "ward_code": request.ward_code,
                    "zone_code": ward["zone_code"],
                    "supervisor_id": request.supervisor_id,
                    "face_reference_photo_url": request.face_reference_photo_url,
                    "onboarding_completed": onboarding_completed,
                    "created_at": current_time
                }
            )

            worker_id = result.lastrowid

        # =========================================================
        # 6. RESPONSE
        # =========================================================

        return {
            "message": "Worker added successfully."
        }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to add worker: {str(e)}"
        )

class AddLeaveRequest(BaseModel):
    worker_id: int
    supervisor_id: int
    leave_type: Literal["Sick", "Casual", "Unpaid"]
    shift_id: Optional[int] = None
    from_date: Optional[date] = None
    to_date: Optional[date] = None
    reason: Optional[str] = None

@supervisor_router.post("/add-leave")
async def add_leave(
    request: AddLeaveRequest,
    api_key: APIKey = Depends(get_api_key)
):
    current_times = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

    try:
        if request.from_date is None and request.to_date is None:
            raise HTTPException(status_code=400,detail="At least one of from_date or to_date is required.")

        from_date = request.from_date or request.to_date
        to_date = request.to_date or request.from_date

        if to_date < from_date:
            raise HTTPException(status_code=400,detail="to_date cannot be before from_date.")

        total_days = (to_date - from_date).days + 1

        with engine.begin() as conn:

            # =========================================================
            # Validate leave request for CURRENT DATE
            # =========================================================

            current_datetime = datetime.now(ist_timezone)
            current_date = current_datetime.date()
            current_time = current_datetime.time()

            if from_date == current_date and to_date == current_date:

                shifts = [
                    dict(row)
                    for row in conn.execute(
                        text("""
                            SELECT
                                shift_id,
                                start_time,
                                end_time
                            FROM shift_master
                            WHERE is_active = 1
                            ORDER BY start_time
                        """)
                    ).mappings().fetchall()
                ]

                # Convert MySQL TIME values from timedelta to time
                for shift in shifts:

                    if isinstance(shift["start_time"], timedelta):
                        shift["start_time"] = (
                            datetime.min + shift["start_time"]
                        ).time()

                    if isinstance(shift["end_time"], timedelta):
                        shift["end_time"] = (
                            datetime.min + shift["end_time"]
                        ).time()

                # =====================================================
                # Find CURRENTLY ACTIVE shift using current time
                # =====================================================

                active_shift = None

                for shift in shifts:

                    if (
                        shift["start_time"] <= current_time
                        and current_time < shift["end_time"]
                    ):
                        active_shift = shift
                        break

                # =====================================================
                # If Shift 2 has STARTED, block ALL leave for today
                # =====================================================

                second_shift = next(
                    (
                        shift
                        for shift in shifts
                        if shift["shift_id"] == 2
                    ),
                    None
                )

                if (
                    second_shift is not None
                    and current_time >= second_shift["start_time"]
                ):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Leave cannot be applied for the current day "
                            "after Shift 2 has started."
                        )
                    )

                # =====================================================
                # If a shift is currently active, don't allow leave
                # for that shift.
                # =====================================================

                if active_shift is not None:

                    active_shift_id = active_shift["shift_id"]

                    # Specific shift requested
                    if request.shift_id is not None:

                        if request.shift_id == active_shift_id:
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    f"Leave cannot be applied for the "
                                    f"currently active Shift {active_shift_id}."
                                )
                            )

                    # NULL shift means leave applies to both shifts
                    else:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                "Leave cannot be applied for both shifts on the current day "
                                f"because Shift {active_shift_id} is currently active. "
                                "You can apply leave only for Shift 2."
                            )
                        )

            worker = conn.execute(
                text("""SELECT worker_id,ward_code,zone_code,supervisor_id FROM workers WHERE worker_id=:worker_id AND status='Active'LIMIT 1"""),
                {"worker_id": request.worker_id}).fetchone()

            if worker is None:
                raise HTTPException(status_code=404,detail="Worker not found or inactive.")

            worker = worker._mapping

            if request.shift_id is not None:

                shift = conn.execute(
                    text("""SELECT shift_id FROM shift_master WHERE shift_id=:shift_id AND is_active=1 LIMIT 1"""),{"shift_id": request.shift_id}).fetchone()

                if shift is None:
                    raise HTTPException(status_code=404,detail="Shift not found or inactive.")

            existing_leave = conn.execute(
                text("""SELECT leave_id
                        FROM leaves
                        WHERE worker_id=:worker_id
                        AND status='Approved'
                        AND start_date<=:to_date
                        AND end_date>=:from_date
                        AND (
                            shift_id IS NULL
                            OR :shift_id IS NULL
                            OR shift_id=:shift_id
                        )
                        LIMIT 1"""),
                {
                    "worker_id": request.worker_id,
                    "from_date": request.from_date,
                    "to_date": request.to_date,
                    "shift_id": request.shift_id
                }
            ).fetchone()

            if existing_leave is not None:
                raise HTTPException(status_code=409,detail="Worker already has approved leave for the selected date range and shift.")

            conn.execute(
                text("""INSERT INTO leaves(
                            worker_id,shift_id,leave_type,start_date,end_date,
                            total_days,reason,status,applied_by,created_at
                        )
                        VALUES(
                            :worker_id,:shift_id,:leave_type,:start_date,:end_date,
                            :total_days,:reason,'Approved',:applied_by,:created_at
                        )"""),
                {
                    "worker_id": request.worker_id,
                    "shift_id": request.shift_id,
                    "leave_type": request.leave_type,
                    "start_date": from_date,
                    "end_date": to_date,
                    "total_days": total_days,
                    "reason": request.reason,
                    "applied_by": request.supervisor_id,
                    "created_at": current_times
                }
            )

        return {"message": "Leave added successfully."}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,detail=f"Failed to add leave: {str(e)}")




