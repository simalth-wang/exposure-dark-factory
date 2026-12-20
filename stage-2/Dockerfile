FROM python:3.12-slim
WORKDIR /app
COPY app.py /app/app.py
ENV PORT=8080 DATA_DIR=/data
VOLUME /data
EXPOSE 8080
CMD ["python3", "/app/app.py"]
