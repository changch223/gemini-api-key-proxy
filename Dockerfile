FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

ENV PORT=8080

EXPOSE 8080

# 回数制限をメモリ上で数えるので worker は1つ。待ち時間の長い判定が並んでも詰まらないようスレッドを使う
CMD ["gunicorn", "-b", ":8080", "--workers", "1", "--threads", "16", "--timeout", "120", "app:app"]
