"""WSGI entry point for cdr.pdhc."""
from app import create_app

app = create_app()

if __name__ == "__main__":
    # Local development server only: the container runs gunicorn (Dockerfile),
    # so bind to loopback rather than every interface (T-0004).
    app.run(host="127.0.0.1", port=9046)
