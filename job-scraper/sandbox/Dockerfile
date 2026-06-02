FROM python:3.12-slim

RUN pip install --no-cache-dir \
    "requests>=2.32" "curl_cffi>=0.7" "lxml>=5.2" "parsel>=1.9"

RUN useradd -m runner
USER runner
WORKDIR /home/runner

COPY proxy.py /home/runner/proxy.py
COPY bootstrap.py /home/runner/bootstrap.py
COPY hitweb.py /home/runner/hitweb.py
COPY utility.py /home/runner/utility.py
