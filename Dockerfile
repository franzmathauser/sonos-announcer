FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Stimme: fester Commit + sha256, damit der Build reproduzierbar ist
ARG VOICE=https://huggingface.co/rhasspy/piper-voices/resolve/5e5cbfd83ff2692b1220d72e3effc4a4a62c6dd7/de/de_DE/thorsten/medium/de_DE-thorsten-medium
ADD ${VOICE}.onnx ${VOICE}.onnx.json /app/voice/
RUN cd /app/voice \
 && printf '%s  %s\n' \
      fd270eb3d1ebf91d763f8a0f949b1b1bebdfefaea18c3aaf8577dd34536e064f de_DE-thorsten-medium.onnx \
      e5bb7410dcbbcc0be6f4544f6bc66612b315ab5cb3099ec44bb46d860bc7cca9 de_DE-thorsten-medium.onnx.json \
    | sha256sum -c - \
 && chmod 644 /app/voice/*

COPY app.py test_app.py test_mcp.py test_audio.py test_tts.py ./
USER nobody
EXPOSE 8080
STOPSIGNAL SIGINT
CMD ["python", "-u", "app.py"]
