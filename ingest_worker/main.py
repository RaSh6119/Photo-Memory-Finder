import base64
import json
import os
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1
from PIL import Image, ExifTags
from io import BytesIO

app = Flask(__name__)

PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT")
EMBED_TOPIC = os.environ.get("PMF_EMBED_TOPIC", "pmf-embed-topic")

storage_client = storage.Client()
firestore_client = firestore.Client()
pubsub_client = pubsub_v1.PublisherClient()
embed_topic_path = pubsub_client.topic_path(PROJECT_ID, EMBED_TOPIC)

@app.post("/")
def handle_pubsub():
    envelope = request.json
    if not envelope:
        return ("Bad Request", 400)

    pubsub_message = envelope["message"]
    data = base64.b64decode(pubsub_message["data"]).decode("utf-8")
    message = eval(data)   # because we published str(dict)

    image_id = message["imageId"]
    bucket_name = message["bucket"]
    gcs_path = message["gcsPath"]

    # --- download from GCS ---
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(gcs_path)
    image_bytes = blob.download_as_bytes()

    # --- extract EXIF ---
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

    # --- update Firestore ---
    firestore_client.collection("images").document(image_id).update({
        "exif": exif_data,
        "status": "ingested",
        "ingestedAt": datetime.now(timezone.utc)
    })

    # --- send to embed-topic ---
    pubsub_client.publish(
        embed_topic_path,
        data=str(message).encode("utf-8")
    )

    return jsonify({"status": "ok"})