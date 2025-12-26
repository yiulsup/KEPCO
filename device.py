import threading
import sys
import socket
import time
import os
import json
import re
import cv2
import subprocess
import serial
import base64
from datetime import datetime

def check_voltage_low():
    try:
        out = subprocess.check_output(["vcgencmd", "get_throttled"]).decode()
        value = int(out.split("=")[1].strip(), 16)
        return (value & 0x1) != 0
    except Exception as e:
        with open("error.log", "a") as f:
            f.write(str(e))
        return False
    
def make_json_time():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

def safe_float_signed(s):
    if s.endswith("+"):
        return float(s[:-1])
    elif s.endswith("-"):
        return -float(s[:-1])
    return float(s)

_log_lock = threading.Lock()

def log_error(msg):
    try:
        with _log_lock:
            with open("error.log", "a", encoding="utf-8") as f:
                f.write(f"[{make_json_time()}] {msg}\n")
    except Exception as e:
        # 마지막 안전망: stderr 로라도 남긴다
        try:
            sys.stderr.write(f"LOG ERROR FAILED: {e} | ORIGINAL: {msg}\n")
        except:
            pass

class Edge:
    def __init__(self, interval, tilt_left, dev_id, data_ip, data_port, image_ip, image_port, save_images=False):
        self.interval = interval
        self.tilt_left = tilt_left
        self.dev_id = dev_id

        self.data_ip = data_ip
        self.data_port = data_port

        self.image_ip = image_ip
        self.image_port = image_port

        self.save_images = save_images

        self.camera_started = False
        self.init_success = False

        # flags
        self.stop_event = threading.Event()
        self.reset_event = threading.Event()
        self.left_active = threading.Event()

        self.ref_left = self._load_ref("left_log.txt")
        self.last_sent = 0

        # sockets
        self.sock_lock = threading.Lock()
        self.sock_data = None

        self.sock_image_lock = threading.Lock()
        self.sock_image = None

        self.serial_no = "EM01"

        self.data_interval = 1
        self.image_interval = 600

        self.last_voltage_state = False

        self.threads = {}
        self.thread_state = {
            "left": False,
            "data": False,
            "camera": False,
            "reset": False,
            "voltage": False,
            "watchdog": False,
        }

    def _load_ref(self, filename):
        try:
            if not os.path.isfile(filename):
                return None

            with open(filename, "r", encoding="utf-8") as f:
                val = f.read().strip()

            if not val:
                return None

            return val

        except Exception as e:
            log_error(f"_load_ref error: {e}")
            return None
        
    def _save_ref(self, value):
        try:
            tmp = "left_log.txt.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(value.strip())
            os.replace(tmp, "left_log.txt")   # atomic replace
        except Exception as e:
            log_error(f"_save_ref error: {e}")

    def _connect_data_socket(self):
        while not self.stop_event.is_set():
            try:
                print(f"[DATA SOCKET] Connecting to {self.data_ip}:{self.data_port}")
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(10)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                s.connect((self.data_ip, self.data_port))

                with self.sock_lock:
                    if self.sock_data:
                        try:
                            self.sock_data.close()
                        except:
                            pass
                    self.sock_data = s

                if hasattr(s, "_buf"):
                    s._buf = ""

                print("[DATA SOCKET] Connected")
                return

            except Exception as e:
                log_error(f"_connect_data_socket: {e}")
                try:
                    s.close()
                except:
                    pass
                time.sleep(2)

    def _recv_json_line(self, sock, timeout=10, buf_attr="_buf"):
        sock.settimeout(timeout)

        if not hasattr(sock, buf_attr):
            setattr(sock, buf_attr, "")

        try:
            while True:
                data = sock.recv(4096)
                if not data:
                    return None

                buf = getattr(sock, buf_attr) + data.decode(errors="ignore")
                if "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    setattr(sock, buf_attr, buf)
                    return line.strip()

                setattr(sock, buf_attr, buf)
        except socket.timeout:
            return ""

        except (ConnectionResetError, BrokenPipeError, OSError):
            return None

    def _sensor_handshake(self, s):
        try:
            hello = {"Division": "Sensor", "CMD": "Bandibul", "Serial": self.serial_no}
            s.sendall((json.dumps(hello) + "\n").encode())
        except Exception as e:
            log_error(f"_sensor_handshake send error: {e}")
            return False

        print("[SENSOR HS] STEP0 sent")

        resp = self._recv_json_line(s, timeout=10)
        if not resp:
            print("[SENSOR HS] no response")
            return False

        try:
            j = json.loads(resp)
        except json.JSONDecodeError:
            print("[SENSOR HS] invalid JSON:", resp)
            return False

        print("[SENSOR HS] STEP1 recv:", j)

        if j.get("fin") != "success":
            return False

        try:
            s.sendall((json.dumps({"fin": "connect"}) + "\n").encode())
        except Exception as e:
            log_error(f"_sensor_handshake send2 error: {e}")
            return False

        print("[SENSOR HS] COMPLETE")
        return True
    
    def reset_thread(self):
        while not self.stop_event.is_set():
            if not self.reset_event.wait(0.1):
                continue

            print("[RESET] RUN")
            try:
                self.tilt_left.reset_input_buffer()
                self.tilt_left.flush()
                self.tilt_left.write(b"reset\r")
                time.sleep(0.3)  # 센서 안정화 대기
            except Exception as e:
                log_error(f"reset_thread serial error: {e}")

            self.ref_left = None
            self.left_active.clear()
            self.last_sent = 0

            print("[RESET] DONE")
            self.reset_event.clear()

    def socket_data_thread(self):
        while not self.stop_event.is_set():

            self._connect_data_socket()
            with self.sock_lock:
                s = self.sock_data
            s.settimeout(10)

            if not self._sensor_handshake(s):
                log_error("data handshake failed")
                continue

            print("[DATA SOCKET] READY")

            while not self.stop_event.is_set():
                line = self._recv_json_line(s)

                if line is None:
                    print("[DATA SOCKET] disconnected")
                    break

                if not line:
                    continue

                try:
                    cmd = json.loads(line)
                    self._process_cmd(cmd)
                except Exception as e:
                    log_error(f"json parse error: {e} raw={line}")

            with self.sock_lock:
                try:
                    self.sock_data.close()
                except:
                    pass
                self.sock_data = None

            time.sleep(2)

    def _send_json_image(self, sock, obj):
        try:
            sock.sendall((json.dumps(obj) + "\n").encode())
            return True
        except Exception as e:
            log_error(f"_send_json_image error: {e}")
            return False

    def _process_cmd(self, cmd):
        c = cmd.get("CMD", "")

        if c == "set_reset":
            print("[CMD] RESET")
            self.reset_event.set()

        elif c == "set_reboot":
            os.system("sync; sudo reboot")

        elif c == "set_delete":
            os.system("rm -rf ./*.txt")

        elif c == "set_led":
            print("[CMD] LED =", cmd.get("val"))

        elif c == "get_led":
            self._send_json_data({"CMD": "get_led", "val": 1})

        elif c == "get_interval_data":
            self._send_json_data({"CMD": "get_interval_data", "val": self.data_interval})
            print(f"the send is for data {self.data_interval}")

        elif c == "set_interval_data":
            self.data_interval = int(cmd.get("val", 5))
            self.last_sent = time.time()
            print("[CMD] DATA INTERVAL SET TO", self.data_interval)

        elif c == "set_interval_image":
            self.image_interval = int(cmd.get("val", 30))
            print("[CMD] IMAGE INTERVAL SET TO", self.image_interval)

        elif c == "get_interval_image":
            self._send_json_data({"CMD": "get_interval_image", "val": self.image_interval})
            print(f"the send is for image {self.image_interval}")

    def _send_json_data(self, obj):
        data = (json.dumps(obj) + "\n").encode()

        with self.sock_lock:
            s = self.sock_data

        if not s:
            return False

        try:
            s.sendall(data)
            return True

        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            log_error(f"_send_json_data send error: {e}")
            try:
                s.close()
            except:
                pass
            with self.sock_lock:
                if self.sock_data == s:
                    self.sock_data = None
            return False
        
    def _parse_left_line(self, line):
        if "Ref:" not in line:
            return

        rv_part, ref_part = line.split("Ref:", 1)

        ref_vals = re.findall(r"[0-9]+\.[0-9]+[+-]", ref_part)
        if len(ref_vals) < 2:
            return

        if not self.ref_left:
            self.ref_left = ",".join(ref_vals)
            self._save_ref(self.ref_left)
            print("[LEFT] Saved ref:", self.ref_left)

        if "RV:" not in rv_part:
            return

        rv_values = rv_part.split("RV:", 1)[1].strip().split(",")
        if len(rv_values) < 3:
            return

        x_raw, y_raw, z_raw = rv_values[0], rv_values[1], rv_values[2]

        # float convert
        ref_x = safe_float_signed(ref_vals[0])
        ref_y = safe_float_signed(ref_vals[1])
        x = safe_float_signed(x_raw)
        y = safe_float_signed(y_raw)

        # adjust
        dx = ref_x - x
        dy = ref_y - y

        adj_x = f"{abs(dx):.3f}{'+' if dx >= 0 else '-'}"
        adj_y = f"{abs(dy):.3f}{'+' if dy >= 0 else '-'}"

        ref_x_raw = ref_vals[0]
        ref_y_raw = ref_vals[1]

        ref_x_sign = ref_x_raw[-1]
        ref_x_value = ref_x_raw[:-1]

        ref_y_sign = ref_y_raw[-1]
        ref_y_value = ref_y_raw[:-1]

        # ============================================================
        # SEND BANDIBUL JSON
        # ============================================================
        payload = {
            "Division": "Sensor",
            "CMD": "Bandibul",
            "Serial": self.serial_no,
            "Time": make_json_time(),
            "X": {"sign": adj_x[-1], "value": adj_x[:-1]},
            "Y": {"sign": adj_y[-1], "value": adj_y[:-1]},
            "Z": {"sign": z_raw[-1], "value": z_raw[:-1]},
            "R_X": {"sign": ref_x_sign, "value": ref_x_value},
            "R_Y": {"sign": ref_y_sign, "value": ref_y_value},
            "R_Z": ""
        }

        now = time.time()
        if now - self.last_sent >= self.data_interval:
            print("gathering data ...") 
            self.init_success = True
            #print("[LEFT JSON SEND]", payload)
            if not self._send_json_data(payload):
                log_error("sensor send failed")
            self.last_sent = now
            with open("/tmp/hb_sensor", "w") as f:
                f.write(make_json_time())


    def left_thread(self):
        ser = self.tilt_left
        active_flag = self.left_active
        buffer = []
        sensor_release = False

        try:
            ser.reset_input_buffer()
            ser.flush()
            ser.write(b"reset\r")
            print("[LEFT] Reset command sent")

            while not self.stop_event.is_set():
                try:
                    data = ser.read(1)
                    if not data:
                        time.sleep(0.01)
                        continue

                    buffer.append(data.decode("utf-8", errors="ignore"))
                    s = "".join(buffer)

                    if "Motion Sensor Start!!!" in s:
                        print("[LEFT] Motion Sensor Started")
                        ser.write(b"reset\r")
                        buffer.clear()

                    elif "sensor is activated!!" in s and not active_flag.is_set():
                        ser.write(b"date 2000-01-01 00:00:00\r")
                        print("[LEFT] Sensor activated. Set date.")
                        buffer.clear()
                        active_flag.set()

                    elif "\n" in s:
                        line, rest = s.split("\n", 1)
                        buffer = list(rest)
                        self._parse_left_line(line.strip())

                    if len(buffer) > 2048:
                        buffer = buffer[-1024:]

                except serial.SerialException:
                    with open("error.log", "a") as f:
                        f.write("serial processing error")
                    time.sleep(2)
                    sensor_release = True
                    break

        except Exception as e:
            with open("error.log", "a") as f:
                f.write("sensor thread error")
            print("[LEFT] thread error:", e)
            sensor_release = True 
            

        if sensor_release == True:
            log_error("sync; sudo reboot in left_thread")
            os.system("sync; sudo reboot")

    def _connect_image_socket(self):
        while not self.stop_event.is_set():
            s = None
            try:
                print(f"[IMG SOCKET] Connecting to {self.image_ip}:{self.image_port}")
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(5)   # ⭐ 핵심
                s.connect((self.image_ip, self.image_port))

                if hasattr(s, "_buf"):
                    s._buf = ""   # ⭐ 반드시 추가

                print("[IMG SOCKET] Connected")
                return s

            except socket.timeout:
                log_error("[IMG SOCKET] connect timeout")

            except Exception as e:
                log_error(f"[IMG SOCKET] Connect failed: {e}")

            finally:
                if s:
                    try:
                        s.close()
                    except:
                        pass

            time.sleep(2)

    def connect_cam(self): 
        cap = cv2.VideoCapture(
            "rtsp://admin:@a1!2!3!4!5!@192.168.0.97:554/Streaming/Channels/101"
        )
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

        if not cap.isOpened():
            print("[CAMERA] fail")
            return None
        return cap
    
    def camera_thread(self):
        cap = None
        last_send = 0

        while not self.stop_event.is_set():

            # ---- RTSP CONNECT ----
            if cap is None:
                cap = self.connect_cam()
                if cap is None:
                    time.sleep(3)
                    continue

            # ---- IMAGE SOCKET CONNECT ----
            sock = self._connect_image_socket()
            if not sock:
                time.sleep(2)
                continue
            sock.settimeout(10)

            # ---- HANDSHAKE ----
            try:
                sock.sendall(json.dumps({
                    "Division": "Camera",
                    "CMD": "Images",
                    "Serial": self.serial_no
                }).encode() + b"\n")

                resp = self._recv_json_line(sock, 10)
                if not resp or json.loads(resp).get("fin") != "success":
                    sock.close()
                    continue

                sock.sendall(b'{"fin":"connect"}\n')
            except Exception as e:
                log_error(f"camera handshake error: {e}")
                sock.close()
                continue

            print("[CAMERA] READY")

            # ---- STREAM LOOP ----
            while not self.stop_event.is_set():
                try:
                    now = time.monotonic()
                    if now - last_send < self.image_interval:
                        time.sleep(0.05)
                        continue

                    for _ in range(3): cap.grab()
                    ret, frame = cap.retrieve()
                    if not ret:
                        raise RuntimeError("frame lost")

                    last_send = now

                    cv2.putText(frame, make_json_time(), (20,40),
                                cv2.FONT_HERSHEY_SIMPLEX,1,(255,255,255),2)

                    ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                    if not ok:
                        continue

                    payload = {
                        "Division":"Camera","CMD":"Image","Serial":self.serial_no,
                        "Time":make_json_time(),"Image":base64.b64encode(jpg).decode()
                    }

                    if not self._send_json_image(sock, payload):
                        raise RuntimeError("image socket lost")


                except Exception as e:
                    log_error(f"camera stream error: {e}")
                    try: sock.close()
                    except: pass
                    break

            try: sock.close()
            except: pass

    def voltage_thread(self):
        while not self.stop_event.is_set():

            is_low = check_voltage_low()

            if is_low and not self.last_voltage_state:
                payload = {
                    "Division": "Camera",
                    "CMD": "Voltage",
                    "Val": "LOW",
                    "Time": make_json_time(),
                    "Serial": self.serial_no
                }
                print("[VOLTAGE] LOW → SEND", payload)
                self._send_json_data(payload)

            self.last_voltage_state = is_low
            time.sleep(5)

    def init_datacheck(self):
        cnt = 0
        while True:
            if cnt == 35 and self.init_success == False:
                print("reboot required")
                os.system("sudo reboot")
                break
            elif cnt == 37:
                #print("data launch success")
                break
            time.sleep(1)
            #print(cnt)
            cnt += 1
        print("data launcher thread exit")

    def start(self):

        # LEFT Sensor Thread
        t_left = threading.Thread(target=self.left_thread, daemon=True)
        t_left.start()
        print("[SYSTEM] LEFT sensor thread started")

        # WAIT FOR REF READY
        print("[SYSTEM] Waiting for LEFT REF...")
        while not self.stop_event.is_set():
            if self.ref_left is not None:
                print("[SYSTEM] LEFT REF OK:", self.ref_left)
                break
            time.sleep(0.1)

        # DATA Socket Thread (Handshake 포함됨)
        t_data = threading.Thread(target=self.socket_data_thread, daemon=True)
        t_data.start()
        print("[SYSTEM] DATA socket started")

        # CAMERA Thread
        if not self.camera_started:
            self.camera_started = True
            t_cam = threading.Thread(target=self.camera_thread, daemon=True)
            t_cam.start()
            print("[SYSTEM] CAMERA thread started")

        # RESET Thread
        t_reset = threading.Thread(target=self.reset_thread, daemon=True)
        t_reset.start()

        # VOLTAGE Thread
        t_voltage = threading.Thread(target=self.voltage_thread, daemon=True)
        t_voltage.start()
        print("[SYSTEM] Voltage monitor started")


        t_init_datacheck = threading.Thread(target=self.init_datacheck, daemon=True)
        t_init_datacheck.start()

        print("[SYSTEM] All threads started")

    def stop(self):
        self.stop_event.set()
        with self.sock_lock:
            if self.sock_data:
                try:
                    self.sock_data.close()
                except:
                    pass

if __name__ == "__main__":
    try:
        UART = "/dev/ttyUSB0"
        BAUD = 9600

        DATA_IP = "119.30.169.167"
        DATA_PORT = 10001

        IMG_IP = "119.30.169.167"
        IMG_PORT = 10002

        tilt_left = serial.Serial(UART, BAUD, timeout=1)

        edge = Edge(
            interval=5,
            tilt_left=tilt_left,
            dev_id="EM0",
            data_ip=DATA_IP, data_port=DATA_PORT,
            image_ip=IMG_IP, image_port=IMG_PORT,
        )
        edge.start()

        while True:
            time.sleep(1)

    except KeyboardInterrupt:
        edge.stop()
        sys.exit(0)

    except Exception as e:
        log_error("[FATAL]")
        print("[FATAL]", e)
        sys.exit(1)



