import os
import uuid
import json  # <--- CHANGED: Added json import
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1

app = Flask(__name__)

# --- CORS Helper Functions (ADDED) ---
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
    return response

app.after_request(add_cors_headers)

# ---------- Config ----------
PROJECT_ID = os.environ.get("GCP_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")
BUCKET_NAME = os.environ.get("PMF_BUCKET_NAME", "pmf-photos")
UPLOAD_TOPIC = os.environ.get("PMF_UPLOAD_TOPIC", "pmf-upload-topic")

# ---------- Clients (created once) ----------
storage_client = storage.Client()
firestore_client = firestore.Client()
pubsub_client = pubsub_v1.PublisherClient()
topic_path = pubsub_client.topic_path(PROJECT_ID, UPLOAD_TOPIC)

# ---------- Routes ----------

@app.get("/")
def health():
    return jsonify({"status": "upload-api-ok"})

@app.post("/upload")
@app.route("/upload", methods=["POST", "OPTIONS"])
def upload_photo():
    # Handle pre-flight OPTIONS request
    if request.method == "OPTIONS":
        return "", 204
    # 1. Get file from request
    if "file" not in request.files:
        return jsonify({"error": "No file part named 'file'"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "Empty filename"}), 400

    # (optional) user id from form or header
    user_id = request.form.get("user_id", "anonymous")

    # 2. Build GCS path
    file_ext = os.path.splitext(file.filename)[1] or ".jpg"
    image_id = str(uuid.uuid4())
    gcs_path = f"uploads/{user_id}/{image_id}{file_ext}"

    # 3. Upload to GCS
    bucket = storage_client.bucket(BUCKET_NAME)
    blob = bucket.blob(gcs_path)
    blob.upload_from_file(file, content_type=file.mimetype)

    # 4. Create Firestore doc
    doc_ref = firestore_client.collection("images").document(image_id)
    doc_data = {
        "imageId": image_id,
        "userId": user_id,
        "bucket": BUCKET_NAME,
        "gcsPath": gcs_path,
        "originalFilename": file.filename,
        "uploadedAt": datetime.now(timezone.utc),
        "status": "uploaded",   # will become 'processed' after workers
    }
    doc_ref.set(doc_data)

    # 5. Publish Pub/Sub message for Ingest Worker
    message = {
        "imageId": image_id,
        "bucket": BUCKET_NAME,
        "gcsPath": gcs_path,
        "userId": user_id,
    }
    
    # --- CHANGED: Use json.dumps to ensure valid JSON format ---
    try:
        payload = json.dumps(message).encode("utf-8")
        future = pubsub_client.publish(topic_path, data=payload)
        future.result() # Wait for the publish to complete to catch errors
        print(f"Published message ID: {future.result()}")
    except Exception as e:
        print(f"Publishing failed: {e}")
        return jsonify({"error": "Failed to trigger processing", "details": str(e)}), 500
    # -----------------------------------------------------------

    # 6. Return response
    return jsonify({
        "message": "Upload successful",
        "imageId": image_id,
        "gcsPath": gcs_path,
    }), 200