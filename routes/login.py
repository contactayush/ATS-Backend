import hashlib
from datetime import datetime
from typing import Literal, Optional, List
from fastapi.security.api_key import APIKey
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from core import *
import json


login_router = APIRouter()


class LoginRequest(BaseModel):
    email: str
    password_hash: str = Field(pattern=r"^[a-fA-F0-9]{128}$",description="SHA-3 512 hash.")
    role: Optional[Literal["IT admin","Department Head","Zonal In-Charge","Supervisor","Sanitary Inspector"]] = None

@login_router.post("/login")
async def login(
    request: LoginRequest,
    api_key: APIKey = Depends(get_api_key)
):
    password_hash = request.password_hash.strip()
    current_time = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

    try:
        with engine.begin() as conn:

            # ============================================================
            # SUPERVISOR LOGIN
            # ============================================================
            if request.role == "Supervisor":

                result = conn.execute(
                    text("""SELECT supervisor_id,full_name,email,password_hash,status,must_reset_password,profile_completed
                        FROM supervisors WHERE email = :email LIMIT 1"""),{"email": request.email}).fetchone()

                if result is None:
                    raise HTTPException(status_code=404,detail="No user found with this email.")

                user = result._mapping

                if user["status"].lower() != "active":
                    raise HTTPException(status_code=403,detail="Your account is not active. Please contact the administrator.")

                if user["password_hash"] != password_hash:
                    raise HTTPException(status_code=401,detail="Incorrect password.")

                conn.execute(text("""UPDATE supervisors SET last_login_at = :last_login_at WHERE supervisor_id = :user_id"""),
                    {"last_login_at": current_time,"user_id": user["supervisor_id"]}
                )

                return {
                    "user_id": user["supervisor_id"],
                    "full_name": user["full_name"],
                    "email": user["email"],
                    "role": "Supervisor",
                    "must_reset_password": user["must_reset_password"],
                    "profile_completed": user["profile_completed"]
                }

            # ============================================================
            # ADMIN LOGIN
            # ============================================================

            result = conn.execute(text("""SELECT admin_id,full_name,email,password_hash,role,status,must_reset_password,scope FROM admin_users WHERE email = :email LIMIT 1
                """),{"email": request.email}).fetchone()

            if result is None:
                raise HTTPException(status_code=404,detail="No user found with this email.")

            user = result._mapping

            if user["status"].lower() != "active":
                raise HTTPException(status_code=403,detail="Your account is not active. Please contact the administrator.")

            if user["password_hash"] != password_hash:
                raise HTTPException(status_code=401,detail="Incorrect password.")

            conn.execute(text("""UPDATE admin_users SET last_login_at = :last_login_at WHERE admin_id = :user_id"""),
                {"last_login_at": current_time,"user_id": user["admin_id"]}
            )

            scope = user["scope"]

            if isinstance(scope, str):
                scope = json.loads(scope)

            if scope is None:
                scope = {}

            return {
                "user_id": user["admin_id"],
                "full_name": user["full_name"],
                "email": user["email"],
                "role": user["role"],
                "must_reset_password": user["must_reset_password"],
                "scope": scope
            }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to login: {str(e)}"
        )

class CreateAdminUserRequest(BaseModel):
    full_name: str
    phone: Optional[str] = None
    email: str
    password: str = Field(pattern=r"^[a-fA-F0-9]{128}$", description="SHA-3 512 hash.")
    role: Literal["IT admin","Department Head","Zonal In-Charge","Supervisor","Sanitary Inspector"]
    ward_code: Optional[int] = None
    ward_codes: Optional[List[int]] = None
    zone_codes: Optional[List[int]] = None
    created_by: str

    @model_validator(mode="after")
    def validate_supervisor_fields(self):
        if self.role == "Supervisor":
            if self.ward_code is None:
                raise ValueError("ward_code is required for Supervisor")
        
        # Zonal In-Charge requires zone
        elif self.role == "Zonal In-Charge":

            if not self.zone_codes:
                raise ValueError("zone_codes is required for Zonal In-Charge")
            if not isinstance(self.zone_codes, list):
                raise ValueError("zone_codes must be an array")
            if any(zone_code is None for zone_code in self.zone_codes):
                raise ValueError("zone_codes cannot contain null values")

        elif self.role == "Sanitary Inspector": 

            if not self.ward_codes: 
                raise ValueError( "ward_codes is required for Sanitary Inspector" ) 
            if not isinstance(self.ward_codes, list): 
                raise ValueError( "ward_codes must be an array" ) 
            if any( ward_code is None or not ward_code for ward_code in self.ward_codes ): 
                raise ValueError( "ward_codes cannot contain null or empty values" )

        return self

    
@login_router.post("/create-user")
async def create_user(
    request: CreateAdminUserRequest,
    api_key: APIKey = Depends(get_api_key)
):

    password_hash = request.password
    current_time = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

    try:
        with engine.begin() as conn:

            if request.role in ("IT admin", "Supervisor"):
                scope = {}

            elif request.role == "Department Head":
                scope = {"scope_type": "all_zones"}

            elif request.role == "Zonal In-Charge":
                scope = {
                    "scope_type": "zones",
                    "zone_codes": list(dict.fromkeys(request.zone_codes))
                }

            elif request.role == "Sanitary Inspector":
                scope = {
                    "scope_type": "wards",
                    "ward_codes": list(dict.fromkeys(request.ward_codes))
                }

            if request.role == "Supervisor":

                # =====================================================
                # Validate ward
                # =====================================================
                ward_result = conn.execute(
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

                if not ward_result:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"No active ward found for ward_code "
                            f"{request.ward_code}."
                        )
                    )

                ward_code = ward_result["ward_code"]

                # =====================================================
                # Check whether ward is already assigned to another
                # active Supervisor
                # =====================================================
                existing_supervisor = conn.execute(
                    text("""
                        SELECT
                            supervisor_id,
                            full_name
                        FROM supervisors
                        WHERE ward_code = :ward_code
                        AND status = 'Active'
                        LIMIT 1
                    """),
                    {
                        "ward_code": ward_code
                    }
                ).mappings().fetchone()

                if existing_supervisor:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"Ward {ward_code} is already assigned "
                            f"to Supervisor "
                            f"{existing_supervisor['full_name']}."
                        )
                    )

                # =====================================================
                # Find zone for ward
                # =====================================================
                zone_result = conn.execute(
                    text("""
                        SELECT zone_code
                        FROM zones
                        WHERE JSON_CONTAINS(
                            ward_codes,
                            CAST(:ward_code AS JSON)
                        )
                        LIMIT 1
                    """),
                    {
                        "ward_code": ward_code
                    }
                ).mappings().fetchone()

                if not zone_result:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"No zone found for ward_code "
                            f"{request.ward_code}."
                        )
                    )

                zone_code = zone_result["zone_code"]

                # =====================================================
                # Check email
                # =====================================================
                existing_email = conn.execute(
                    text("""
                        SELECT supervisor_id
                        FROM supervisors
                        WHERE email = :email
                        LIMIT 1
                    """),
                    {
                        "email": request.email
                    }
                ).fetchone()

                if existing_email:
                    raise HTTPException(
                        status_code=409,
                        detail="Supervisor with this email already exists."
                    )

                # =====================================================
                # Insert Supervisor
                # =====================================================
                result = conn.execute(
                    text("""
                        INSERT INTO supervisors
                        (
                            full_name,
                            phone,
                            email,
                            password_hash,
                            ward_code,
                            zone_code,
                            profile_completed,
                            status,
                            last_login_at,
                            must_reset_password,
                            created_at,
                            created_by,
                            updated_at
                        )
                        VALUES
                        (
                            :full_name,
                            :phone,
                            :email,
                            :password_hash,
                            :ward_code,
                            :zone_code,
                            0,
                            'Active',
                            NULL,
                            1,
                            :created_at,
                            :created_by,
                            NULL
                        )
                    """),
                    {
                        "full_name": request.full_name,
                        "phone": request.phone,
                        "email": request.email,
                        "password_hash": password_hash,
                        "ward_code": ward_code,
                        "zone_code": zone_code,
                        "created_at": current_time,
                        "created_by": request.created_by
                    }
                )

            else:

                existing_email = conn.execute(
                    text("""SELECT admin_id FROM admin_users WHERE email = :email LIMIT 1"""),
                    {"email": request.email}
                ).fetchone()

                if existing_email:
                    raise HTTPException(status_code=409, detail="User with this email already exists.")

                if request.role == "Zonal In-Charge":

                    zone_codes = list(dict.fromkeys(request.zone_codes))

                    # =====================================================
                    # Validate that all zones exist
                    # =====================================================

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
                        raise HTTPException(status_code=400,detail="One or more zone_codes are invalid.")

                    scope = {"scope_type": "zones","zone_codes": zone_codes}

                if request.role == "Sanitary Inspector":

                    ward_codes = list(dict.fromkeys(request.ward_codes))

                    # =====================================================
                    # Validate that all wards exist and are active
                    # =====================================================

                    ward_placeholders = []
                    ward_params = {}

                    for index, ward_code in enumerate(ward_codes):

                        param_name = f"ward_code_{index}"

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
                        raise HTTPException(status_code=400,detail=("One or more ward_codes are " "invalid or inactive."))

                    scope = {"scope_type": "wards","ward_codes": ward_codes}

                scope_json = json.dumps(scope)

                result = conn.execute(
                    text("""INSERT INTO admin_users
                        (full_name,phone,email,password_hash,role,scope,status,must_reset_password,
                         last_login_at,created_at,created_by,updated_at)
                        VALUES
                        (:full_name,:phone,:email,:password_hash,:role,:scope,'Active',1,NULL,:created_at,:created_by,NULL)"""),
                    {
                        "full_name": request.full_name,
                        "phone": request.phone,
                        "email": request.email,
                        "password_hash": password_hash,
                        "role": request.role,
                        "scope": scope_json,
                        "created_at": current_time,
                        "created_by": request.created_by
                    }
                )

            user_id = result.lastrowid

        return {
            "status": "success",
            "message": "User created successfully.",
            "user_id": user_id,
            "role": request.role
        }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create user: {str(e)}")

class ResetPasswordRequest(BaseModel):
    email: str
    role: Literal["IT admin", "Department Head", "Zonal In-Charge", "Supervisor", "Sanitary Inspector"]
    old_password_hash: str = Field(pattern=r"^[a-fA-F0-9]{128}$", description="SHA-3 512 hash.")
    new_password_hash: str = Field(pattern=r"^[a-fA-F0-9]{128}$", description="SHA-3 512 hash.")
    updated_by: str

@login_router.post("/update-password")
async def reset_password(
    request: ResetPasswordRequest,
    api_key: APIKey = Depends(get_api_key)
):
    old_password_hash = request.old_password_hash.strip()
    new_password_hash = request.new_password_hash.strip()
    current_time = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

    if old_password_hash == new_password_hash:
        raise HTTPException(status_code=406,detail="The old and new password are the same.")

    try:
        with engine.begin() as conn:

            if request.role == "Supervisor":
                table = "supervisors"
                id_column = "supervisor_id"
            else:
                table = "admin_users"
                id_column = "admin_id"

            result = conn.execute(
                text(f"""SELECT {id_column}, password_hash, must_reset_password FROM {table} WHERE email = :email LIMIT 1"""),{"email": request.email}).fetchone()

            if result is None:
                raise HTTPException(status_code=404,detail=f"User with email {request.email} does not exist.")

            user = result._mapping

            if user["must_reset_password"] != 1:
                raise HTTPException(status_code=400,detail="Password is already reset.")

            if user["password_hash"] != old_password_hash:
                raise HTTPException(status_code=401,detail="The old password is not correct.")

            conn.execute(
                text(f"""UPDATE {table} SET password_hash = :password_hash, must_reset_password = 0,updated_at = :updated_at,updated_by = :updated_by WHERE {id_column} = :user_id
                """),
                {
                    "password_hash": new_password_hash,
                    "updated_at": current_time,
                    "updated_by": request.updated_by,
                    "user_id": user[id_column]
                }
            )

        return {
            "status": "success",
            "message": "Password reset successfully.",
            "role": request.role
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to reset password: {str(e)}"
        )