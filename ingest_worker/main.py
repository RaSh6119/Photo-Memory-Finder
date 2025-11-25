import ast
import base64
import json
import os
from datetime import datetime, timezone
from io import BytesIO

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1
from PIL import Image, ExifTags

app = Flask(__name__)

PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT")
EMBED_TOPIC = os.environ.get("PMF_EMBED_TOPIC", "pmf-embed-topic")

storage_client = storage.Client()
firestore_client = firestore.Client()
pubsub_client = pubsub_v1.PublisherClient()
embed_topic_path = pubsub_client.topic_path(PROJECT_ID, EMBED_TOPIC)


@app.post("/")
def handle_event():
    envelope = request.get_json(silent=True)
    if not envelope:
        print("No JSON received")
        return ("", 400)

    # Eventarc Pub/Sub event structure:
    # { ..., "data": { "message": { "data": "...", "attributes": {...} } } }
    if "data" not in envelope or "message" not in envelope["data"]:
        print(f"Unexpected envelope: {json.dumps(envelope)[:500]}")
        return ("", 400)

    message = envelope["data"]["message"]

    if "data" not in message:
        print("No data field in message")
        return ("", 400)

    try:
        payload_str = base64.b64decode(message["data"]).decode("utf-8")
        # upload-api published str(dict), not JSON, so use literal_eval
        payload = ast.literal_eval(payload_str)
    except Exception as e:
        print("Failed to decode message:", e)
        return ("", 400)

    print("Decoded payload:", payload)

    image_id = payload["imageId"]
    bucket_name = payload["bucket"]
    gcs_path = payload["gcsPath"]

    # ---- download file from GCS ----
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(gcs_path)
    image_bytes = blob.download_as_bytes()

    # ---- EXIF extraction ----
    exif_data = {}
    try:
        image = Image.open(BytesIO(image_bytes))
        exif_raw = image._getexif()
        if exif_raw:
            for tag, val in exif_raw.items():
                name = ExifTags.TAGS.get(tag, tag)
                exif_data[name] = val
    except Exception as e:
        print("EXIF extraction failed:", e)

    # ---- update Firestore ----
    firestore_client.collection("images").document(image_id).update(
        {
            "exif": exif_data,
            "status": "ingested",
            "ingestedAt": datetime.now(timezone.utc),
        }
    )

    # ---- publish to embed-topic ----
    pubsub_client.publish(
        embed_topic_path,
        data=str(payload).encode("utf-8"),
    )

    return jsonify({"status": "ok"})
