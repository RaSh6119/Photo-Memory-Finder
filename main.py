import os
import uuid
import json
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1

app = Flask(__name__)

# Access control
def add_cors_headers(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
    return response

app.after_request(add_cors_headers)

# Config data
PROJECT_ID = os.environ.get("GCP_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")
BUCKET_NAME = os.environ.get("PMF_BUCKET_NAME", "pmf-photos")
UPLOAD_TOPIC = os.environ.get("PMF_UPLOAD_TOPIC", "pmf-upload-topic")

# Clients
storage_client = storage.Client()
firestore_client = firestore.Client()
pubsub_client = pubsub_v1.PublisherClient()
topic_path = pubsub_client.topic_path(PROJECT_ID, UPLOAD_TOPIC)

@app.get("/")
def health():
    return jsonify({"status": "upload-api-ok"})

@app.post("/upload")
@app.route("/upload", methods=["POST", "OPTIONS"])
def upload_photo():
    if request.method == "OPTIONS":
        return "", 204
    if "file" not in request.files:
        return jsonify({"error": "No file part named 'file'"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "Empty filename"}), 400

    user_id = request.form.get("user_id", "anonymous")

    file_ext = os.path.splitext(file.filename)[1] or ".jpg"
    image_id = str(uuid.uuid4())
    gcs_path = f"uploads/{user_id}/{image_id}{file_ext}"

    # Upload to GCS
    bucket = storage_client.bucket(BUCKET_NAME)
    blob = bucket.blob(gcs_path)
    blob.upload_from_file(file, content_type=file.mimetype)

    # Create Firestore doc
    doc_ref = firestore_client.collection("images").document(image_id)
    doc_data = {
        "imageId": image_id,
        "userId": user_id,
        "bucket": BUCKET_NAME,
        "gcsPath": gcs_path,
        "originalFilename": file.filename,
        "uploadedAt": datetime.now(timezone.utc),
        "status": "uploaded",
    }
    doc_ref.set(doc_data)

    # Pub/Sub message for Ingest Worker
    message = {
        "imageId": image_id,
        "bucket": BUCKET_NAME,
        "gcsPath": gcs_path,
        "userId": user_id,
    }
    
    try:
        payload = json.dumps(message).encode("utf-8")
        future = pubsub_client.publish(topic_path, data=payload)
        future.result()
        print(f"Published message ID: {future.result()}")
    except Exception as e:
        print(f"Publishing failed: {e}")
        return jsonify({"error": "Failed to trigger processing", "details": str(e)}), 500

    # Return response
    return jsonify({
        "message": "Upload successful",
        "imageId": image_id,
        "gcsPath": gcs_path,
    }), 200