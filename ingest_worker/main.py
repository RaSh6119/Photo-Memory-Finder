import ast
import base64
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
def handle_pubsub_push():
    envelope = request.get_json(silent=True)
    if not envelope or "message" not in envelope:
        print("Bad Pub/Sub push request:", envelope)
        return ("Bad Request", 400)

    message = envelope["message"]
    if "data" not in message:
        print("No data in Pub/Sub message")
        return ("Bad Request", 400)

    # decode original payload from upload-api
    try:
        payload_str = base64.b64decode(message["data"]).decode("utf-8")
        payload = ast.literal_eval(payload_str)   # we published str(dict)
    except Exception as e:
        print("Failed to decode payload:", e)
        return ("Bad Request", 400)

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

    # Pub/Sub push expects a 200
    return jsonify({"status": "ok"})
