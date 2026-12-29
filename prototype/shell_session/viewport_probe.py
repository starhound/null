import json, os, subprocess
from pty_blocks import Session
s=Session(os.path.abspath('bash_integration.bash'))
frames=[]
def frame():
    frames.append([s.cols,s.rows,list(s.raw)])
    s.raw.clear()
try:
    s.wait_marker('B',1)
    s.send("printf 'BEFORE-%s\\n' saved\r")
    s.wait_marker('B',2)
    frame()
    s.send('vim -Nu NONE -i NONE -n -X\r')
    s.wait_for(lambda:b'\x1b[?1049h' in s.raw,'alt')
    s.send('iPRIVATE-VIM-TEXT')
    s.wait_for(lambda:b'PRIVATE-VIM-TEXT' in s.raw,'edit')
    frame()
    s.resize(41,97)
    s.wait_for(lambda:b'PRIVATE-VIM-TEXT' in s.raw,'repaint')
    frame()
    s.send('\x1b:q!\r')
    s.wait_marker('B',3)
    done = s.last_marker('D')
    assert done is not None and done.exit_status == 0
    frame()
finally:s.close()
subprocess.run(['node','viewport.cjs'],input=json.dumps(frames).encode(),check=True)
