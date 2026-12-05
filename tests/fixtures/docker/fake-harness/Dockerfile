# Test Harness image: same user, HOME and work directory as the real one, with a fake agy.
FROM python:3.12-slim
COPY fakeagy.py /opt/fakeagy.py
RUN useradd --uid 10001 --create-home --home-dir /home/agy --shell /usr/sbin/nologin agy \
 && install -d -o 10001 -g 10001 /work
ENV HOME=/home/agy
USER 10001
WORKDIR /work
ENTRYPOINT ["python3", "/opt/fakeagy.py"]
