import hashlib
from datetime import datetime
from typing import Literal, Optional, List,Dict, Any
from fastapi.security.api_key import APIKey
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from core import *
import json


user_router = APIRouter()

class UserManagementHomeRequest(BaseModel):
    email: str

@user_router.post("/user-management-home")
async def user_management_home(request: UserManagementHomeRequest,api_key: APIKey = Depends(get_api_key)):
    try:
        with engine.begin() as conn:

            # Validate IT Admin
            admin = conn.execute(
                text("""
                    SELECT admin_id, role
                    FROM admin_users
                    WHERE email = :email
                    LIMIT 1
                """),
                {"email": request.email}
            ).mappings().fetchone()

            if not admin:
                raise HTTPException(404, "User not found.")

            if admin["role"] != "IT admin":
                raise HTTPException(403,"Only IT Admin can access User Management.")

            # Summary
            summary = conn.execute(
                text("""
                    SELECT
                        (
                            SELECT COUNT(*)
                            FROM admin_users
                            WHERE status = 'active'
                        ) +
                        (
                            SELECT COUNT(*)
                            FROM supervisors
                            WHERE status = 'active'
                        ) AS total_active_accounts,

                        (
                            SELECT COUNT(*)
                            FROM supervisors
                            WHERE status = 'active'
                        ) AS total_supervisors,

                        (
                            SELECT COUNT(*)
                            FROM admin_users
                            WHERE status = 'active'
                            AND role IN (
                                'IT admin',
                                'Department Head',
                                'Zonal In-Charge',
                                'Sanitary Inspector'
                            )
                        ) AS total_admin_roles,

                        (
                            SELECT COUNT(*)
                            FROM admin_users
                            WHERE status = 'active'
                            AND must_reset_password = 1
                        ) +
                        (
                            SELECT COUNT(*)
                            FROM supervisors
                            WHERE status = 'active'
                            AND must_reset_password = 1
                            OR profile_completed = 0
                        ) AS users_not_logged_in_first_time
                """)
            ).mappings().fetchone()

            # All users
            users = conn.execute(
                text("""
                    SELECT
                        full_name AS user_name,
                        email,
                        role,
                        scope AS access_scope,
                        last_login_at AS last_seen,
                        status,
                        phone
                    FROM admin_users

                    UNION ALL

                    SELECT
                        s.full_name AS user_name,
                        s.email,
                        'Supervisor' AS role,
                        JSON_OBJECT(
                            'scope_type', 'wards',
                            'ward_codes', JSON_ARRAY(s.ward_code),
                            'ward_names', JSON_ARRAY(w.ward_name)
                        ) AS access_scope,
                        s.last_login_at AS last_seen,
                        s.status,
                        s.phone
                    FROM supervisors s
                    LEFT JOIN wards w
                        ON w.ward_code = s.ward_code

                    ORDER BY user_name
                """)
            ).mappings().all()

            user_list = []

            for user in users:
                scope = user["access_scope"]

                if isinstance(scope, str):
                    try:
                        scope = json.loads(scope)
                    except json.JSONDecodeError:
                        pass

                user_list.append({
                    "user_name": user["user_name"],
                    "email_id": user["email"],
                    "role": user["role"],
                    "access_scope": scope,
                    "last_seen": user["last_seen"],
                    "status": user["status"],
                    "phone": user["phone"]
                })

            return {
                "data": {
                    "summary": dict(summary),
                    "users": user_list
                }
            }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500,f"Failed to fetch user management home data: {str(e)}")

class EditUserAccountRequest(BaseModel):
    target_email: str
    full_name: Optional[str] = None
    new_email: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[Literal["IT admin","Department Head","Zonal In-Charge","Supervisor","Sanitary Inspector"]] = None
    scope: Optional[Dict[str, Any]] = None
    ward_code: Optional[int] = None
    password_hash: Optional[str] = Field(default=None,pattern=r"^[a-fA-F0-9]{128}$")
    status: Optional[Literal["Active", "Inactive"]] = None

@user_router.put("/edit-user-account")
async def edit_user_account(
    request: EditUserAccountRequest,
    api_key=Depends(get_api_key)
):
    try:
        current_datetime = datetime.now(ist_timezone)

        with engine.begin() as conn:

            # =========================================================
            # 1. Find target user in admin_users
            # =========================================================
            target_user = conn.execute(
                text("""
                    SELECT
                        admin_id AS user_id,
                        full_name,
                        email,
                        phone,
                        role,
                        scope,
                        NULL AS ward_code,
                        password_hash,
                        must_reset_password,
                        status
                    FROM admin_users
                    WHERE email = :target_email
                    LIMIT 1
                """),
                {
                    "target_email": request.target_email
                }
            ).mappings().fetchone()

            target_table = "admin_users"

            # =========================================================
            # 2. If not found, check supervisors
            # =========================================================
            if not target_user:

                target_user = conn.execute(
                    text("""
                        SELECT
                            supervisor_id AS user_id,
                            full_name,
                            email,
                            phone,
                            'Supervisor' AS role,
                            NULL AS scope,
                            ward_code,
                            password_hash,
                            must_reset_password,
                            status
                        FROM supervisors
                        WHERE email = :target_email
                        LIMIT 1
                    """),
                    {
                        "target_email": request.target_email
                    }
                ).mappings().fetchone()

                target_table = "supervisors"

            if not target_user:
                raise HTTPException(status_code=404,detail="User account not found.")

            # =========================================================
            # 3. Do not allow editing IT admin account
            #    if you want only other users to be managed.
            #    Remove this block if IT admin should be editable.
            # =========================================================
            if (target_table == "admin_users" and target_user["role"] == "IT admin"):
                raise HTTPException(status_code=400,detail="IT admin account cannot be edited.")

            # =========================================================
            # 4. Validate new email
            # =========================================================
            if request.new_email:

                existing_admin = conn.execute(
                    text("""
                        SELECT admin_id
                        FROM admin_users
                        WHERE email = :new_email
                        LIMIT 1
                    """),
                    {
                        "new_email": request.new_email
                    }
                ).mappings().fetchone()

                existing_supervisor = conn.execute(
                    text("""
                        SELECT supervisor_id
                        FROM supervisors
                        WHERE email = :new_email
                        LIMIT 1
                    """),
                    {
                        "new_email": request.new_email
                    }
                ).mappings().fetchone()

                # If new_email belongs to the same target account,
                # it is allowed.
                if existing_admin:
                    if not (
                        target_table == "admin_users"
                        and existing_admin["admin_id"]
                        == target_user["user_id"]
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail="Email is already registered."
                        )

                if existing_supervisor:
                    if not (
                        target_table == "supervisors"
                        and existing_supervisor["supervisor_id"]
                        == target_user["user_id"]
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail="Email is already registered."
                        )

            # =========================================================
            # 5. Validate role / scope / assignments
            # =========================================================

            if target_table == "supervisors":

                # -----------------------------------------------------
                # Supervisor can only have Supervisor role
                # -----------------------------------------------------
                if request.role and request.role != "Supervisor":
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Supervisor account cannot be changed "
                            "to another role."
                        )
                    )

                # Supervisor does not use JSON scope
                if request.scope is not None:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Scope cannot be set for Supervisor. "
                            "Use ward_code instead."
                        )
                    )

                # -----------------------------------------------------
                # Supervisor ward assignment
                # -----------------------------------------------------
                if request.ward_code is not None:

                    # First check ward exists and is active
                    ward = conn.execute(
                        text("""
                            SELECT ward_code
                            FROM wards
                            WHERE ward_code = :ward_code
                            AND is_active = 1
                            LIMIT 1
                        """),
                        {
                            "ward_code": request.ward_code
                        }
                    ).mappings().fetchone()

                    if not ward:
                        raise HTTPException(
                            status_code=400,
                            detail="Invalid or inactive ward_code."
                        )

                    # Check whether this ward is already assigned
                    # to another ACTIVE supervisor
                    existing_supervisor = conn.execute(
                        text("""
                            SELECT
                                supervisor_id,
                                full_name
                            FROM supervisors
                            WHERE ward_code = :ward_code
                            AND status = 'active'
                            AND supervisor_id != :supervisor_id
                            LIMIT 1
                        """),
                        {
                            "ward_code": request.ward_code,
                            "supervisor_id": target_user["user_id"]
                        }
                    ).mappings().fetchone()

                    if existing_supervisor:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Ward {request.ward_code} is already assigned "
                                f"to Supervisor "
                                f"{existing_supervisor['full_name']}."
                            )
                        )


            else:

                current_role = target_user["role"]
                new_role = request.role or current_role

                # -----------------------------------------------------
                # Admin account cannot become Supervisor
                # -----------------------------------------------------
                if new_role == "Supervisor":
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Admin account cannot be changed to "
                            "Supervisor."
                        )
                    )

                # -----------------------------------------------------
                # Zonal In-Charge
                # -----------------------------------------------------

                if new_role == "Zonal In-Charge":

                    if request.scope is not None:

                        if request.scope.get("scope_type") != "zones":
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    "Zonal In-Charge scope_type must "
                                    "be 'zones'."
                                )
                            )

                        zone_codes = request.scope.get("zone_codes")

                        if (
                            not isinstance(zone_codes, list)
                            or not zone_codes
                        ):
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    "At least one zone_code is required "
                                    "for Zonal In-Charge."
                                )
                            )

                        # Remove duplicate zone codes
                        zone_codes = list(dict.fromkeys(zone_codes))

                        # -------------------------------------------------
                        # Validate that all zones exist
                        # -------------------------------------------------
                        zone_placeholders = []
                        zone_params = {}

                        for index, zone_code in enumerate(zone_codes):
                            param_name = f"zone_code_{index}"

                            zone_placeholders.append(
                                f":{param_name}"
                            )

                            zone_params[param_name] = zone_code

                        zone_count = conn.execute(
                            text(f"""
                                SELECT COUNT(*) AS zone_count
                                FROM zones
                                WHERE zone_code IN (
                                    {", ".join(zone_placeholders)}
                                )
                            """),
                            zone_params
                        ).scalar()

                        if zone_count != len(zone_codes):
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    "One or more zone_codes are invalid."
                                )
                            )

                        request.scope["zone_codes"] = zone_codes

                # -----------------------------------------------------
                # Sanitary Inspector
                # -----------------------------------------------------
                elif new_role == "Sanitary Inspector":

                    if request.scope is not None:

                        if request.scope.get("scope_type") != "wards":
                            raise HTTPException(status_code=400,detail=("Sanitary Inspector scope_type must " "be 'wards'."))

                        ward_codes = request.scope.get("ward_codes")

                        if (not isinstance(ward_codes, list) or not ward_codes):
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    "At least one ward_code is required "
                                    "for Sanitary Inspector."
                                )
                            )

                        # Remove duplicate ward codes
                        ward_codes = list(dict.fromkeys(ward_codes))

                        # -------------------------------------------------
                        # Validate that all wards exist and are active
                        # -------------------------------------------------
                        ward_placeholders = []
                        ward_params = {}

                        for index, ward_code in enumerate(ward_codes):
                            param_name = f"si_ward_code_{index}"

                            ward_placeholders.append(
                                f":{param_name}"
                            )

                            ward_params[param_name] = ward_code

                        ward_count = conn.execute(
                            text(f"""
                                SELECT COUNT(*) AS ward_count
                                FROM wards
                                WHERE is_active = 1
                                AND ward_code IN (
                                    {", ".join(ward_placeholders)}
                                )
                            """),
                            ward_params
                        ).scalar()

                        if ward_count != len(ward_codes):
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    "One or more ward_codes are "
                                    "invalid or inactive."
                                )
                            )

                        request.scope["ward_codes"] = ward_codes

                # -----------------------------------------------------
                # IT admin / Department Head
                # -----------------------------------------------------
                else:

                    if request.scope is not None:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                "Scope is only applicable to "
                                "Zonal In-Charge and "
                                "Sanitary Inspector."
                            )
                        )

            # =========================================================
            # 6. Build update fields
            # =========================================================
            update_fields = []
            update_params = {"updated_at": current_datetime}

            if request.full_name is not None:
                update_fields.append("full_name = :full_name")
                update_params["full_name"] = request.full_name

            if request.new_email is not None:
                update_fields.append("email = :new_email")
                update_params["new_email"] = request.new_email

            if request.phone is not None:
                update_fields.append("phone = :phone")
                update_params["phone"] = request.phone

            if request.status is not None:
                update_fields.append("status = :status")
                update_params["status"] = request.status

            # =========================================================
            # 7. Update admin_users
            # =========================================================
            if target_table == "admin_users":

                if request.role is not None:
                    update_fields.append("role = :role")
                    update_params["role"] = request.role

                if request.scope is not None:
                    update_fields.append("scope = :scope")
                    update_params["scope"] = json.dumps(request.scope )

                # If role is changed FROM a scoped role to a
                # non-scoped role, clear the old scope.
                elif (
                    request.role is not None
                    and request.role in {
                        "IT admin",
                        "Department Head"
                    }
                    and target_user["scope"] is not None
                ):
                    update_fields.append("scope = NULL")

                # -----------------------------------------------------
                # Password reset
                # -----------------------------------------------------
                if request.password_hash is not None:
                    update_fields.append(
                        "password_hash = :password_hash"
                    )
                    update_fields.append(
                        "must_reset_password = 1"
                    )

                    update_params["password_hash"] = (
                        request.password_hash
                    )

                if not update_fields:
                    raise HTTPException(
                        status_code=400,
                        detail="No changes provided."
                    )

                update_params["user_id"] = target_user["user_id"]

                conn.execute(
                    text(f"""
                        UPDATE admin_users
                        SET
                            {", ".join(update_fields)}
                        WHERE admin_id = :user_id
                    """),
                    update_params
                )

            # =========================================================
            # 8. Update supervisors
            # =========================================================
            else:

                if request.ward_code is not None:

                    ward = conn.execute(
                        text("""
                            SELECT ward_code
                            FROM wards
                            WHERE ward_code = :ward_code
                              AND is_active = 1
                            LIMIT 1
                        """),
                        {
                            "ward_code": request.ward_code
                        }
                    ).mappings().fetchone()

                    if not ward:
                        raise HTTPException(
                            status_code=400,
                            detail="Invalid or inactive ward_code."
                        )

                    update_fields.append(
                        "ward_code = :ward_code"
                    )
                    update_params["ward_code"] = request.ward_code

                # -----------------------------------------------------
                # Password reset
                # -----------------------------------------------------
                if request.password_hash is not None:
                    update_fields.append(
                        "password_hash = :password_hash"
                    )
                    update_fields.append(
                        "must_reset_password = 1"
                    )

                    update_params["password_hash"] = (
                        request.password_hash
                    )

                if not update_fields:
                    raise HTTPException(
                        status_code=400,
                        detail="No changes provided."
                    )

                update_params["user_id"] = target_user["user_id"]

                conn.execute(
                    text(f"""
                        UPDATE supervisors
                        SET
                            {", ".join(update_fields)}
                        WHERE supervisor_id = :user_id
                    """),
                    update_params
                )

            # =========================================================
            # 9. Fetch updated user
            # =========================================================
            if target_table == "admin_users":

                updated_user = conn.execute(
                    text("""
                        SELECT
                            admin_id AS user_id,
                            full_name,
                            email,
                            phone,
                            role,
                            scope,
                            must_reset_password,
                            status,
                            updated_at
                        FROM admin_users
                        WHERE admin_id = :user_id
                        LIMIT 1
                    """),
                    {
                        "user_id": target_user["user_id"]
                    }
                ).mappings().fetchone()

                response_data = dict(updated_user)

                if response_data.get("scope"):
                    if isinstance(response_data["scope"], str):
                        response_data["scope"] = json.loads(
                            response_data["scope"]
                        )
                else:
                    response_data["scope"] = None

            else:

                updated_user = conn.execute(
                    text("""
                        SELECT
                            supervisor_id AS user_id,
                            full_name,
                            email,
                            phone,
                            'Supervisor' AS role,
                            ward_code,
                            must_reset_password,
                            status,
                            updated_at
                        FROM supervisors
                        WHERE supervisor_id = :user_id
                        LIMIT 1
                    """),
                    {
                        "user_id": target_user["user_id"]
                    }
                ).mappings().fetchone()

                response_data = dict(updated_user)

            return {
                "status": "success",
                "message": "User account updated successfully.",
                "user": response_data
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update user account: {str(e)}"
        )

class WorkerDetailsDashboardRequest(BaseModel):
    email: str

@user_router.post("/worker-details-dashboard")
async def worker_details_dashboard(
    request: WorkerDetailsDashboardRequest,
    api_key=Depends(get_api_key)
):
    try:
        with engine.begin() as conn:

            # =====================================================
            # 1. VERIFY IT ADMIN
            # =====================================================

            admin = conn.execute(
                text("""
                    SELECT
                        admin_id,
                        full_name,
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

            if not admin:
                raise HTTPException(status_code=404,detail="Admin user not found.")

            if str(admin["status"]).lower() != "active":
                raise HTTPException(status_code=403,detail="Admin user is inactive.")

            if admin["role"] != "IT admin":
                raise HTTPException(status_code=403,detail="Only IT admin can access this endpoint.")

            # =====================================================
            # 2. FETCH ALL WORKERS
            # =====================================================

            workers_query = text("""
                SELECT
                    w.worker_id,
                    w.full_name AS worker_name,
                    w.ward_code,
                    wd.ward_name,
                    w.designation,
                    w.relation_name AS father_name,
                    w.face_reference_photo_url AS reference_photo_url,
                    w.status AS worker_status,
                    s.full_name AS supervisor_name
                FROM workers w

                LEFT JOIN wards wd
                    ON wd.ward_code = w.ward_code

                LEFT JOIN supervisors s
                    ON s.supervisor_id = w.supervisor_id

                ORDER BY
                    wd.ward_name,
                    w.full_name
            """)

            worker_rows = conn.execute(
                workers_query
            ).mappings().all()

            # =====================================================
            # 3. BUILD RESPONSE
            # =====================================================

            workers = []

            for worker in worker_rows:

                workers.append(
                    {
                        "worker_id": worker["worker_id"],
                        "worker_name": worker["worker_name"],
                        "ward_code": worker["ward_code"],
                        "ward_name": worker["ward_name"],
                        "designation": worker["designation"],
                        "father_name": worker["father_name"],
                        "supervisor_name": worker["supervisor_name"],
                        "reference_photo_url": worker["reference_photo_url"],
                        "status": worker["worker_status"]
                    }
                )

            # =====================================================
            # 4. FINAL RESPONSE
            # =====================================================

            return {
                "total_workers": len(workers),
                "workers": workers
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch worker details: {str(e)}"
        )

class EditWorkerRequest(BaseModel):
    email: str
    worker_id: int
    full_name: Optional[str] = None
    father_name: Optional[str] = None
    phone: Optional[str] = None
    designation: Optional[str] = None
    status: Optional[Literal["Active", "Inactive"]] = None
    face_reference_photo_url: Optional[str] = None

@user_router.post("/edit-worker")
async def edit_worker(
    request: EditWorkerRequest,
    api_key=Depends(get_api_key)
):
    try:

        with engine.begin() as conn:

            # =========================================================
            # 1. CHECK USER
            # =========================================================

            admin = conn.execute(
                text("""
                    SELECT
                        admin_id,
                        full_name,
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

            supervisor = None

            if admin:

                if str(admin["status"]).lower() != "active":
                    raise HTTPException(status_code=403,detail="User is inactive.")

                if admin["role"] != "IT admin":
                    raise HTTPException(status_code=403,detail="Only IT admin can edit worker details.")

                user_role = "IT admin"

            else:

                supervisor = conn.execute(
                    text("""
                        SELECT
                            supervisor_id,
                            full_name,
                            ward_code,
                            status
                        FROM supervisors
                        WHERE email = :email
                        LIMIT 1
                    """),
                    {
                        "email": request.email
                    }
                ).mappings().fetchone()

                if not supervisor:
                    raise HTTPException(status_code=404,detail="User not found.")

                if str(supervisor["status"]).lower() != "active":
                    raise HTTPException(status_code=403,detail="Supervisor is inactive.")

                user_role = "Supervisor"

            # =====================================================
            # 2. CHECK WORKER EXISTS
            # =====================================================

            worker = conn.execute(
                text("""
                    SELECT
                        worker_id,
                        full_name,
                        relation_name,
                        phone,
                        designation,
                        supervisor_id,
                        ward_code,
                        face_reference_photo_url,
                        onboarding_completed
                        status
                    FROM workers
                    WHERE worker_id = :worker_id
                    LIMIT 1
                """),
                {
                    "worker_id": request.worker_id
                }
            ).mappings().fetchone()

            if not worker:
                raise HTTPException(status_code=404,detail="Worker not found.")

            if user_role == "Supervisor":

                if worker["supervisor_id"] != supervisor["supervisor_id"]:
                    raise HTTPException(status_code=403,detail="You can only edit workers assigned to you.")

                if worker["ward_code"] != supervisor["ward_code"]:
                    raise HTTPException(status_code=403,detail="Worker does not belong to your assigned ward.")

            # =====================================================
            # 3. BUILD UPDATE FIELDS
            # =====================================================

            update_fields = []
            update_params = {
                "worker_id": request.worker_id
            }

            if request.full_name is not None:
                update_fields.append(
                    "full_name = :full_name"
                )
                update_params["full_name"] = request.full_name

            if request.father_name is not None:
                update_fields.append(
                    "relation_name = :relation_name"
                )
                update_params["relation_name"] = request.father_name

            if request.phone is not None:
                update_fields.append(
                    "phone = :phone"
                )
                update_params["phone"] = request.phone

            if request.designation is not None:
                update_fields.append(
                    "designation = :designation"
                )
                update_params["designation"] = request.designation

            if request.status is not None:
                update_fields.append(
                    "status = :status"
                )
                update_params["status"] = request.status

            if request.face_reference_photo_url is not None:

                update_fields.append("face_reference_photo_url = :face_reference_photo_url")

                update_params["face_reference_photo_url"] = (request.face_reference_photo_url)

                update_fields.append("onboarding_completed = :onboarding_completed")

                update_params["onboarding_completed"] = 1

            # =====================================================
            # 4. CHECK THAT AT LEAST ONE FIELD IS PROVIDED
            # =====================================================

            if not update_fields:
                raise HTTPException(status_code=400,detail="At least one worker field must be provided for update.")

            # =====================================================
            # 5. UPDATE WORKER
            # =====================================================

            update_query = text(f"""
                UPDATE workers
                SET
                    {", ".join(update_fields)}
                WHERE worker_id = :worker_id
            """)

            conn.execute(
                update_query,
                update_params
            )

            # =====================================================
            # 6. FETCH UPDATED WORKER
            # =====================================================

            updated_worker = conn.execute(
                text("""
                    SELECT
                        worker_id,
                        full_name AS worker_name,
                        ward_code,
                        designation,
                        relation_name AS father_name,
                        phone,
                        face_reference_photo_url AS reference_photo_url,
                        status
                    FROM workers
                    WHERE worker_id = :worker_id
                    LIMIT 1
                """),
                {
                    "worker_id": request.worker_id
                }
            ).mappings().fetchone()

        # =========================================================
        # 7. RESPONSE
        # =========================================================

        return {"message": "Worker details updated successfully."}

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to edit worker details: {str(e)}"
        )

class DeleteWorkerRequest(BaseModel):
    email: str
    worker_id: int

@user_router.post("/delete-worker")
async def delete_worker(
    request: DeleteWorkerRequest,
    api_key=Depends(get_api_key)
):
    try:
        with engine.begin() as conn:

            # =====================================================
            # 1. VERIFY IT ADMIN
            # =====================================================

            admin = conn.execute(
                text("""
                    SELECT
                        admin_id,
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

            if admin["role"] != "IT admin":
                raise HTTPException(
                    status_code=403,
                    detail="Only IT admin can delete workers."
                )

            # =====================================================
            # 2. CHECK WORKER EXISTS
            # =====================================================

            worker = conn.execute(
                text("""
                    SELECT
                        worker_id,
                        full_name
                    FROM workers
                    WHERE worker_id = :worker_id
                    LIMIT 1
                """),
                {
                    "worker_id": request.worker_id
                }
            ).mappings().fetchone()

            if not worker:
                raise HTTPException(
                    status_code=404,
                    detail="Worker not found."
                )

            # =====================================================
            # 3. DELETE WORKER
            # =====================================================

            conn.execute(text("""DELETE FROM workers WHERE worker_id = :worker_id"""),{"worker_id": request.worker_id})

        # =========================================================
        # 4. RESPONSE
        # =========================================================

        return {"message": "Worker deleted successfully."}

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete worker: {str(e)}"
        )

class ZoneWardListRequest(BaseModel):
    email: str
    include_supervisor: int = 0


@user_router.post("/zone-ward-list-it")
async def zone_ward_list(
    request: ZoneWardListRequest,
    api_key=Depends(get_api_key)
):
    try:
        with engine.begin() as conn:

            # =====================================================
            # 1. VALIDATE IT ADMIN
            # =====================================================

            admin = conn.execute(
                text("""
                    SELECT
                        admin_id,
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

            if admin["role"] != "IT admin":
                raise HTTPException(
                    status_code=403,
                    detail="Only IT admin can access this endpoint."
                )

            # =====================================================
            # 2. VALIDATE include_supervisor
            # =====================================================

            if request.include_supervisor not in (0, 1):
                raise HTTPException(status_code=400,detail="include_supervisor must be either 0 or 1.")

            # =====================================================
            # 3. INCLUDE SUPERVISOR = 1
            #
            # Return ONLY wards
            # =====================================================

            if request.include_supervisor == 1:

                ward_query = text("""
                    SELECT
                        w.ward_code,
                        w.ward_name,
                        s.full_name AS supervisor_name,
                        s.supervisor_id
                    FROM wards w
                    LEFT JOIN supervisors s
                        ON s.ward_code = w.ward_code
                        AND LOWER(TRIM(s.status)) = 'active'
                    ORDER BY
                        w.ward_code
                """)

                ward_rows = conn.execute(
                    ward_query
                ).mappings().all()

                wards = []

                for row in ward_rows:

                    wards.append(
                        {
                            "ward_code": row["ward_code"],
                            "ward_name": row["ward_name"],
                            "supervisor_id":row["supervisor_id"],
                            "supervisor_name": row["supervisor_name"]
                        }
                    )

                return {"total_wards": len(wards),"wards": wards}

            # =====================================================
            # 4. INCLUDE SUPERVISOR = 0
            #
            # Return zones with their wards
            # =====================================================

            zone_ward_query = text("""
                SELECT
                    z.zone_code,
                    z.zone_name,
                    w.ward_code,
                    w.ward_name
                FROM zones z
                LEFT JOIN wards w
                    ON w.zone_code = z.zone_code
                ORDER BY
                    z.zone_code,
                    w.ward_code
            """)

            rows = conn.execute(
                zone_ward_query
            ).mappings().all()

            # =====================================================
            # 5. BUILD ZONE RESPONSE
            # =====================================================

            zones_data = {}

            for row in rows:

                zone_code = row["zone_code"]

                if zone_code not in zones_data:

                    zones_data[zone_code] = {
                        "zone_code": zone_code,
                        "zone_name": row["zone_name"],
                        "wards": []
                    }

                if row["ward_code"] is None:
                    continue

                zones_data[zone_code]["wards"].append(
                    {
                        "ward_code": row["ward_code"],
                        "ward_name": row["ward_name"]
                    }
                )

            zones = list(zones_data.values())

            # =====================================================
            # 6. FINAL RESPONSE
            # =====================================================

            return {
                "total_zones": len(zones),
                "zones": zones
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch zone and ward list: {str(e)}"
        )











