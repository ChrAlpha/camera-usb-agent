"""A full-screen test scene on a monitor the camera looks at, with a show-and-confirm handshake.

The person opens the page once on the monitor's browser and makes it full screen. The page
polls the server, draws the wanted scene and acknowledges what it drew, and whether the
scene is actually on screen: not behind the click-for-full-screen overlay and not in a
hidden tab. `show()` returns only after the live page shows this very request, so a capture
never sees the previous scene or the overlay. The poll doubles as a heartbeat, so a closed
tab or a sleeping computer is noticed.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
import time
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

# ColorChecker 24 in sRGB (BabelColor averages, D65), dark skin top left, landscape.
CHART = [(115, 82, 68), (194, 150, 130), (98, 122, 157), (87, 108, 67), (133, 128, 177), (103, 189, 170),
         (214, 126, 44), (80, 91, 166), (193, 90, 99), (94, 60, 108), (157, 188, 64), (224, 163, 46),
         (56, 61, 150), (70, 148, 73), (175, 54, 60), (231, 199, 31), (187, 86, 149), (8, 133, 161),
         (243, 243, 242), (200, 200, 200), (160, 160, 160), (122, 122, 121), (85, 85, 85), (52, 52, 52)]
SCENE = re.compile(r"grey|chart|solid:[0-9a-fA-F]{6}")
HEARTBEAT_S = 3.0      # the page polls every 0.3 s; older than this means nobody is drawing
SETTLE_S = 1.5         # let the monitor finish the redraw before the shutter

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>camera test scene</title>
<style>html,body{margin:0;height:100%;background:#000;overflow:hidden;cursor:none}
#go{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;color:#ccc;
font:28px sans-serif;background:#222;cursor:pointer}canvas{display:block}</style></head><body>
<canvas id="c"></canvas><div id="go">Click for full screen</div><script>
const P=__CHART__, c=document.getElementById('c'), x=c.getContext('2d'); let drawn=null;
// The scene counts as shown only without the overlay and in a visible tab. F11 full screen
// sends no click, so filling the screen also removes the overlay.
const ready=()=>!document.getElementById('go')&&document.visibilityState==='visible';
function uncover(){const g=document.getElementById('go');if(g)g.remove();if(drawn)ack(drawn);}
document.getElementById('go').onclick=()=>{document.documentElement.requestFullscreen().catch(()=>{});uncover();};
addEventListener('resize',()=>{if(innerWidth>=screen.width&&innerHeight>=screen.height)uncover();});
document.addEventListener('visibilitychange',()=>drawn&&ack(drawn));
function ack(s){fetch(`/ack?token=${s.token}&scene=${encodeURIComponent(s.scene)}&w=${c.width}&h=${c.height}`+
 `&ready=${ready()?1:0}`);}
function draw(s){c.width=innerWidth;c.height=innerHeight;const W=c.width,H=c.height;
 if(s.scene==='chart'){x.fillStyle='#111111';x.fillRect(0,0,W,H);
  const p=Math.min(W*0.72/6.8,H*0.72/4.6),g=p*0.2,w=6*p+5*g,h=4*p+3*g,x0=(W-w)/2,y0=(H-h)/2;
  P.forEach((v,i)=>{x.fillStyle=`rgb(${v[0]},${v[1]},${v[2]})`;
   x.fillRect(x0+(i%6)*(p+g),y0+Math.floor(i/6)*(p+g),p,p);});}
 else{x.fillStyle=s.scene==='grey'?'#777777':'#'+s.scene.slice(6);x.fillRect(0,0,W,H);}
 drawn=s;ack(s);}
async function poll(){try{const s=await (await fetch('/state')).json();
 if(!drawn||s.token!==drawn.token||c.width!==innerWidth||c.height!==innerHeight)draw(s);}catch(e){}
 setTimeout(poll,300);}
addEventListener('resize',()=>drawn&&draw(drawn));poll();</script></body></html>
""".replace("__CHART__", json.dumps(CHART))


class SceneState:
    def __init__(self):
        self.lock = threading.Lock()
        self.wanted = {"scene": "grey", "token": 0}
        self.shown = None
        self.heartbeat = 0.0

    def status(self) -> dict:
        with self.lock:
            age = time.time() - self.heartbeat if self.heartbeat else None
            return {"wanted": dict(self.wanted), "shown": self.shown,
                    "heartbeat_age_s": round(age, 2) if age is not None else None}


def make_server(port: int) -> ThreadingHTTPServer:
    state = SceneState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, body: str, kind: str = "application/json", code: int = 200):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/state":
                with state.lock:
                    state.heartbeat = time.time()
                    self.send(json.dumps(state.wanted))
            elif url.path == "/ack":
                with state.lock:
                    state.shown = {"scene": query.get("scene"), "token": int(query.get("token", -1)),
                                   "width": int(query.get("w", 0)), "height": int(query.get("h", 0)),
                                   "on_screen": query.get("ready") == "1", "at_unix": round(time.time(), 3)}
                self.send("{}")
            elif url.path == "/status":
                self.send(json.dumps(state.status()))
            elif url.path == "/":
                self.send(PAGE, "text/html; charset=utf-8")
            else:
                self.send('{"error": "not found"}', code=404)

        def do_POST(self):
            url = urlparse(self.path)
            scene = parse_qs(url.query).get("scene", [""])[0]
            if url.path != "/show" or not SCENE.fullmatch(scene):
                self.send('{"error": "POST /show?scene=grey|chart|solid:RRGGBB"}', code=400)
                return
            with state.lock:
                state.wanted = {"scene": scene, "token": state.wanted["token"] + 1}
                self.send(json.dumps(state.wanted))

    # Every interface, so a browser on the Windows side of WSL or another device can reach it.
    return ThreadingHTTPServer(("0.0.0.0", port), Handler)


def serve(port: int) -> None:
    try:
        server = make_server(port)
    except OSError as exc:
        raise OSError(f"port {port} is unavailable ({exc.strerror}); another process may own it. Pick another "
                      "port and tell the person the new URL.") from None
    print(json.dumps({"listening": f"http://localhost:{port}/",
                      "ask_the_person": f"Open http://localhost:{port}/ on the monitor the camera sees and click "
                                        "for full screen."}), flush=True)
    server.serve_forever()


def show(url: str, scene: str, wait_s: float = 300, prompt=None) -> dict:
    """Request a scene and return once the live page has drawn this request and settled."""
    if not SCENE.fullmatch(scene):
        raise ValueError("scene is grey, chart or solid:RRGGBB")
    base = url.rstrip("/")
    with urlopen(Request(f"{base}/show?scene={scene}", method="POST"), timeout=10) as reply:
        token = json.load(reply)["token"]
    deadline, told = time.monotonic() + wait_s, set()
    while True:
        with urlopen(f"{base}/status", timeout=10) as reply:
            status = json.load(reply)
        alive = status["heartbeat_age_s"] is not None and status["heartbeat_age_s"] < HEARTBEAT_S
        shown = status["shown"] or {}
        drawn = shown.get("token") == token and shown.get("scene") == scene
        if alive and drawn and shown.get("on_screen"):
            time.sleep(SETTLE_S)
            return status
        problem = ("closed" if not alive else "covered" if drawn else None)
        if problem and problem not in told and prompt:
            prompt(f"No page is drawing: open {base}/ on the monitor the camera sees, full screen." if not alive
                   else "The scene page is open but not on screen: click it for full screen and keep it in front.")
            told.add(problem)
        if time.monotonic() > deadline:
            raise TimeoutError(f"the page did not draw {scene!r} within {wait_s:.0f} s: {json.dumps(status)}")
        time.sleep(0.2)

