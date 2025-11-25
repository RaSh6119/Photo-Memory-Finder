from flask import Flask, request
from google.cloud import storage, firestore
import base64, json, datetime as dt

app = Flask(__name__)

PROJECT_ID = "photomemoryfinder"
PMF_BUCKET_NAME = "pmf-photos"
PMF_IMAGES_COLLECTION = "images"

storage_client = storage.Client()
firestore_client = firestore.Client(project=PROJECT_ID)

@app.post("/")
def handle_pubsub_push():
    envelope = request.get_json()
    if not envelope:
        return ("Bad Request: no JSON", 400)

    msg = envelope.get("message")
    if not msg or "data" not in msg:
        return ("Bad Request: no message.data", 400)

    # Decode Pub/Sub message
    payload = json.loads(
        base64.b64decode(msg["data"]).decode("utf-8")
    )

    image_id = payload["imageId"]
    bucket = payload["bucket"]
    gcs_path = payload["gcsPath"]

    # 1) Download object (just to prove it works – you can extend later)
    blob = storage_client.bucket(bucket).blob(gcs_path)
    image_bytes = blob.download_as_bytes()

    # 2) Update Firestore document
    doc_ref = firestore_client.collection(PMF_IMAGES_COLLECTION).document(image_id)
    doc_ref.set(
        {
            "status": "ingested",
            "ingestedAt": dt.datetime.utcnow(),
        },
        merge=True,
    )

    # (Later: extract EXIF/OCR and publish to embed-topic here)

    return ("OK", 200)
