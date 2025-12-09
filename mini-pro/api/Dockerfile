FROM public.ecr.aws/lambda/python:3.11

# (1) 필수 빌드 도구 설치
RUN yum install -y gcc gcc-c++ make tar xz

# (2) ffmpeg static binary 다운로드 & 설치
RUN curl -L -o /tmp/ffmpeg.tar.xz \
    https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz \
    && tar -xf /tmp/ffmpeg.tar.xz -C /tmp \
    && cp /tmp/ffmpeg-*/ffmpeg /usr/bin/ffmpeg \
    && cp /tmp/ffmpeg-*/ffprobe /usr/bin/ffprobe \
    && chmod +x /usr/bin/ffmpeg /usr/bin/ffprobe \
    && ffmpeg -version

WORKDIR /var/task

# (3) requirements 설치
COPY requirements.txt .
RUN pip install --upgrade pip && \
    pip install --prefer-binary --no-cache-dir -r requirements.txt

# (4) 소스 복사
COPY main.py .
COPY rag/ ./rag
COPY utils/ ./utils

CMD ["main.handler"]
