import firebase_admin
from firebase_admin import credentials, storage

# Initialize Firebase using Application Default Credentials
cred = credentials.ApplicationDefault()

firebase_admin.initialize_app(cred,{"projectId": "project-331083a5-d3a3-42fa-ab2"},name="ats")

# Get bucket
bucket = storage.bucket("project-331083a5-d3a3-42fa-ab2.firebasestorage.app",app=firebase_admin.get_app("ats"))

# Path of the PDF inside the bucket
storage_path = ("reports/attendance/attendance_report_20260907_133711_5240b4f2.pdf")

# Local file where PDF will be downloaded
local_path = "attendance_report.pdf"

# Download
blob = bucket.blob(storage_path)
blob.download_to_filename(local_path)

print(f"PDF downloaded successfully: {local_path}")