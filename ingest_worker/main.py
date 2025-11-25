import ast
import base64
import os
from datetime import datetime, timezone
from io import BytesIO

from flask import Flask, request, jsonify
from google.cloud import storage, firestore, pubsub_v1
from google.api_core.exceptions import NotFound
from PIL import Image, ExifTags

app = Flask(__name__)

# -------------------------------------------------------------------
# Config / clients
# -------------------------------------------------------------------

PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT")
EMBED_TOPIC = os.environ.get("PMF_EMBED_TOPIC", "pmf-embed-topic")
IMAGES_COLLECTION = os.environ.get("PMF_IMAGES_COLLECTION", "images")

storage_client = storage.Client()
firestore_client = firestore.Client()
pubsub_client = pubsub_v1.PublisherClient()
embed_topic_path = pubsub_client.topic_path(PROJECT_ID, EMBED_TOPIC)


# -------------------------------------------------------------------
# Helper functions
# -------------------------------------------------------------------

def _extract_pubsub_message(envelope: dict):
    """
    Supports both:
      1) Custom Pub/Sub push:
         { "message": { "data": "..." } }

      2) Eventarc-ish CloudEvent:
         { "data": { "message": { "data": "..." } } }
    """
    if not envelope:
        return None

    msg = envelope.get("message")
    if isinstance(msg, dict):
        return msg

    data = envelope.get("data")
    if isinstance(data, dict) and isinstance(data.get("message"), dict):
        return data["message"]

    return None


def _decode_payload(message: dict):
    """Decode the dict that upload-api published as str(dict)."""
    raw = message.get("data")
    if raw is None:
        raise ValueError("No 'data' field in Pub/Sub message")

    payload_str = base64.b64decode(raw).decode("utf-8")
    # upload-api publishes str(dict), not JSON
    return ast.literal_eval(payload_str)


# -------------------------------------------------------------------
# Main handler
# -------------------------------------------------------------------

@app.post("/")
def handle_pubsub_push():
    envelope = request.get_json(silent=True)
    if envelope is None:
        print("No JSON in request body")
        return ("Bad Request: no JSON", 400)

    message = _extract_pubsub_message(envelope)
    if not message:
        print("Unexpected Pub/Sub envelope:", envelope)
        # Ack so bad messages don't retry forever
        return ("Bad Request: bad envelope", 200)

    # ---- Decode upload payload ----
    try:
        payload = _decode_payload(message)
    except Exception as e:
        print("Failed to decode payload:", e, "raw:", message.get("data"))
        return ("Bad Request: decode error", 200)

    print("Decoded payload:", payload)

    image_id = payload.get("imageId")
    bucket_name = payload.get("bucket")
    gcs_path = payload.get("gcsPath")

    if not (image_id and bucket_name and gcs_path):
        print("Missing required fields in payload:", payload)
        return ("Bad Request: missing fields", 200)

    # ----------------------------------------------------------------
    # 1) Try to read image + EXIF (optional – safe to fail)
    # ----------------------------------------------------------------
    exif_data = {}
    try:
        bucket = storage_client.bucket(bucket_name)
        blob = bucket.blob(gcs_path)

        if blob.exists():
            image_bytes = blob.download_as_bytes()
            try:
                img = Image.open(BytesIO(image_bytes))
                exif_raw = img._getexif()
                if exif_raw:
                    for tag, val in exif_raw.items():
                        name = ExifTags.TAGS.get(tag, tag)
                        exif_data[name] = val
            except Exception as e:
                print("EXIF extraction failed (probably non-image):", e)
        else:
            print(f"GCS object does not exist: gs://{bucket_name}/{gcs_path}")
    except Exception as e:
        print("Error accessing GCS:", e)

    # ----------------------------------------------------------------
    # 2) ALWAYS update Firestore to ingested, even if EXIF/GCS failed
    # ----------------------------------------------------------------
    try:
        firestore_client.collection(IMAGES_COLLECTION).document(image_id).update(
            {
                "exif": exif_data,
                "status": "ingested",
                "ingestedAt": datetime.now(timezone.utc),
            }
        )
        print(f"Firestore updated for image_id={image_id}")
    except NotFound:
        print(f"Firestore doc not found for image_id={image_id}")
        # You can choose 200 or 500; keep 200 to avoid retries
        return ("Firestore doc not found", 200)
    except Exception as e:
        print("Failed to update Firestore for image_id", image_id, ":", e)
        return ("Internal error updating Firestore", 500)

    # ----------------------------------------------------------------
    # 3) Publish to embed topic (non-fatal)
    # ----------------------------------------------------------------
    try:
        pubsub_client.publish(
            embed_topic_path,
            data=str(payload).encode("utf-8"),
        )
        print(f"Published to embed topic for image_id={image_id}")
    except Exception as e:
        print("Failed to publish to embed topic:", e)

    return jsonify({"status": "ok"}), 200


# For local testing (ignored in Cloud Run)
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), debug=True)
