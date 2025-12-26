0. 현재 Edge 프로세스의 Thread 구조도

Thread	함수	역할
Main	start()	전체 스레드 생성 및 감독
T1	left_thread	UART Motion Sensor 수신
T2	socket_data_thread	서버 Data Socket 연결 + 제어 명령 RX
T3	camera_thread	RTSP → 서버 이미지 전송
T4	reset_thread	reset_event 감시
T5	voltage_thread	저전압 감시
T6	init_datacheck	데이터 미전송 시 watchdog reboot

1. 개요

본 시스템은 Bandibul 센서(UART), RTSP 네트워크 카메라, 전원 상태 감시, 그리고 TCP 기반 서버 통신을 통합한 임베디드 Edge 소프트웨어이다.

Raspberry Pi 기반으로 설계되었으며, 장기간 무인 운용 환경에서도 안정적으로 동작하도록 자동 재접속, JSON 파싱 보호, 버퍼 오염 방지 구조를 포함한다.

2. 시스템 아키텍처
+-------------+        TCP 10001         +-------------+
|  Bandibul   | ----------------------> |   Server    |
|  Sensor     |   JSON Sensor Packet    |             |
+-------------+                         +-------------+
       |
       | UART (/dev/ttyUSB0)
       |
+----------------------------------------------------+
|                   EDGE DEVICE                     |
|                                                    |
| +------------+    TCP 10002   +----------------+  |
| |  RTSP CAM  | ------------> |  Image Socket  |  |
| +------------+  JSON Base64   +----------------+  |
|                                                    |
| Voltage Monitor, Auto-Reconnect, Watchdog Logic    |
+----------------------------------------------------+

3. 주요 기능
모듈	기능
Bandibul Sensor	UART 기반 좌표 센서 수신 및 기준 보정
Camera	RTSP 영상 프레임 수집 후 JPEG Base64 송신
Data Socket	TCP JSON 명령 수신 및 제어
Image Socket	영상 전용 TCP 채널
Voltage Monitor	저전압 감지 시 서버 통보
Reset Thread	서버 명령에 따른 센서 리셋
Auto Reconnect	모든 TCP 소켓 자동 재연결
JSON Stream Parser	파편 JSON 복원 버퍼 시스템

4. 핵심 안정화 설계
4.1 소켓별 독립 수신 버퍼 구조
def _recv_json_line(self, sock, timeout=10, buf_attr="_buf"):
    if not hasattr(sock, buf_attr):
        setattr(sock, buf_attr, "")


모든 TCP 소켓 객체에 개별 수신 버퍼 _buf 를 귀속시켜

재접속 / 타임아웃 / 끊김 발생 시 JSON 파편 섞임 현상 제거

4.2 재연결 시 버퍼 강제 초기화
if hasattr(s, "_buf"):
    s._buf = ""


TCP reconnect 시 이전 JSON fragment 완전 제거

현장 장애의 90% 원인인 “handshake JSON 깨짐” 원천 차단

4.3 RTSP 프레임 지연 제거 구조
for _ in range(3): cap.grab()
ret, frame = cap.retrieve()

RTSP 내부 버퍼를 강제 소모하여 항상 최신 프레임만 전송

5. 장애 복구 로직
장애	대응
TCP 끊김	자동 재연결
JSON 깨짐	소켓별 독립 버퍼
센서 오류	자동 리셋
전압 저하	서버 알림
데이터 미수신	Watchdog Reboot

6. 전송 포맷 예시
센서 데이터
{
  "Division": "Sensor",
  "CMD": "Bandibul",
  "Serial": "EM01",
  "Time": "2025-12-26 09:21:33.251",
  "X": {"sign": "+", "value": "0.123"},
  "Y": {"sign": "-", "value": "0.231"},
  "Z": {"sign": "+", "value": "1.232"}
}

이미지 데이터
{
  "Division": "Camera",
  "CMD": "Image",
  "Serial": "EM01",
  "Time": "2025-12-26 09:21:35.109",
  "Image": "/9j/4AAQSkZJRgABAQAAAQABAAD..."
}


