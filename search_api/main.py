from flask import Flask
app = Flask(__name__)

@app.get("/")
def root():
    return "search-api-ok"