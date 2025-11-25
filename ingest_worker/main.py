from flask import Flask, request
from google.cloud import storage, firestore
import base64
import json
from datetime import datetime, timezone

app = Flask(__name__)

db = firestore.Client()
storage_client = storage.Client()

@app.post("/")
def handle_pubsub():
    try:
        envelope = request.get_json(silent=True)

        if not envelope:
            return ("No JSON received", 400)

        # Pub/Sub message in Eventarc has body in `message.data`
        if "message" not in envelope:
            return ("Invalid Pub/Sub message", 400)

        message = envelope["message"]
        data = message.get("data")

        if not data:
            return ("No data field", 400)

        # Decode Base64 payload
        payload = json.loads(base64.b64decode(data).decode("utf-8"))
        print("Decoded message:", payload)

        bucket_name = payload["bucket"]
        gcs_path = payload["gcsPath"]
        image_id = payload["imageId"]
        user_id = payload["userId"]

        # Download file
        bucket = storage_client.bucket(bucket_name)
        blob = bucket.blob(gcs_path)

        try:
            file_bytes = blob.download_as_bytes()
        except Exception as e:
            print("ERROR downloading from GCS:", str(e))
            return ("Failed to download", 500)

        # Update Firestore
        db.collection("images").document(image_id).update({
            "status": "ingested",
            "ingestedAt": datetime.now(timezone.utc)
        })

        print("Successfully ingested:", image_id)
        return ("OK", 200)

    except Exception as e:
        print("Exception:", str(e))
        return ("Internal error", 500)