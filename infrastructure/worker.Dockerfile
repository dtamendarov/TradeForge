FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libseccomp2 && rm -rf /var/lib/apt/lists/* && mkdir /ipc && chown 65534:65534 /ipc
COPY packages/mandate_runtime/v1/worker.py /worker.py
USER 65534:65534
CMD ["python","-I","-B","/worker.py"]
