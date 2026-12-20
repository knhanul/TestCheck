FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY connect ./connect
COPY app.py nuni_auth.py schema.sql index.html ui.js ./
ENV CHECK_HOME=/data
CMD ["uvicorn","app:app","--host","0.0.0.0","--port","8780","--no-proxy-headers"]
