FROM python:3.12-slim
WORKDIR /app
COPY wol_helper.py ./
USER 65534:65534
CMD ["python", "-B", "-u", "wol_helper.py"]
