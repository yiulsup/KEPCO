import time
import os

HB_SENSOR = "/tmp/hb_sensor"
HB_CAMERA = "/tmp/hb_camera"

SENSOR_TIMEOUT = 600
CAMERA_TIMEOUT = 1200 

def file_age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except:
        return 10 

while True:
    age_sensor = file_age(HB_SENSOR)
    age_camera = file_age(HB_CAMERA)
    #print(age_sensor)
    #print(age_camera)

    if age_sensor > SENSOR_TIMEOUT:
        os.system("sudo reboot")

    if age_camera > CAMERA_TIMEOUT:
        os.system("sudo reboot")

    time.sleep(10)
