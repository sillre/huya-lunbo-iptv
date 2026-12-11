FROM python:3.11-alpine
WORKDIR /app
COPY huya_lunbo_server.py /app/huya_lunbo_server.py
EXPOSE 8799
ENV HOST=0.0.0.0 PORT=8799 HUYA_PAGES=2
CMD ["python3", "/app/huya_lunbo_server.py"]
