# Official Apify base image with Python 3.12 (https://hub.docker.com/r/apify/actor-python).
FROM apify/actor-python:3.12

# Tesseract OCR with the languages that are preinstalled for the Actor (src/ocr.py PREINSTALLED_LANGUAGES);
# other languages are downloaded at run time when requested.
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-nor tesseract-ocr-swe tesseract-ocr-dan tesseract-ocr-fin \
      tesseract-ocr-deu tesseract-ocr-fra tesseract-ocr-spa tesseract-ocr-ita tesseract-ocr-por tesseract-ocr-nld \
      tesseract-ocr-pol \
 && rm -rf /var/lib/apt/lists/* \
 && tesseract --version
USER myuser

# Install dependencies first so Docker can cache this layer between source-only changes.
COPY --chown=myuser:myuser requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && pip freeze

# Copy the source code (see .dockerignore for what is excluded).
COPY --chown=myuser:myuser . ./

# Fail the build early on syntax errors.
RUN python3 -m compileall -q src/

CMD ["python3", "-m", "src"]
