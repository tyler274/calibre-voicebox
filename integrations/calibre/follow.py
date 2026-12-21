"""One read-only Studio peer for the lifetime of a Read Along dialog."""
import json
import secrets
from math import sqrt
from time import monotonic

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtMultimedia import QAudioBufferOutput, QAudioFormat
from PyQt6.QtNetwork import QHostAddress
from PyQt6.QtWebSockets import QWebSocketServer

from . import performance


ORIGINS = {'https://dabney.moe', 'tauri://localhost', 'http://tauri.localhost', 'https://tauri.localhost'}


class Session(QObject):
    def __init__(self, reader, root, source, report):
        super().__init__(reader)
        self.reader, self.root, self.source, self.report = reader, root, source, report
        self.peer = self.bound = None
        self.seq = 0
        self.level = self.sampled = 0
        self.token = secrets.token_urlsafe(24)
        self.expires = monotonic() + 90
        self.server = QWebSocketServer('Read Along', QWebSocketServer.SslMode.NonSecureMode, self)
        self.server.setHandshakeTimeout(3000)
        self.server.setMaxPendingConnections(2)
        self.server.originAuthenticationRequired.connect(lambda auth: auth.setAllowed(auth.origin() in ORIGINS))
        self.server.newConnection.connect(self.accept)
        if not self.server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0):
            raise RuntimeError(self.server.errorString())
        self.code = f'{self.server.serverPort()}:{self.token}'
        fmt = QAudioFormat()
        fmt.setSampleRate(24000)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        self.tap = QAudioBufferOutput(fmt, self)
        self.tap.audioBufferReceived.connect(self.sample)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.send)
        self.timer.start(40)

    def accept(self):
        socket = self.server.nextPendingConnection()
        if not socket:
            return
        socket.setParent(self)
        socket.disconnected.connect(socket.deleteLater)
        if self.peer or socket.origin() not in ORIGINS or not socket.peerAddress().isLoopback():
            socket.abort()
            return
        socket.setMaxAllowedIncomingFrameSize(64)
        socket.setMaxAllowedIncomingMessageSize(64)
        socket.binaryMessageReceived.connect(lambda _: socket.abort())
        timeout = QTimer(socket)
        timeout.setSingleShot(True)
        timeout.timeout.connect(socket.abort)
        timeout.start(3000)

        def pair(token):
            if (self.peer or not self.token or monotonic() >= self.expires
                    or not secrets.compare_digest(token.encode(), self.token.encode())):
                socket.abort()
                return
            timeout.stop()
            self.peer = socket
            self.server.close()
            self.code = self.token = ''
            self.expires = monotonic() + 4 * 3600
            socket.disconnected.connect(self.close)
            self.reader.player.setAudioBufferOutput(self.tap)
            self.report('Following in Studio. Calibre alone plays audio.')
            self.send()

        socket.textMessageReceived.connect(pair)

    def sample(self, buffer):
        if not buffer.isValid() or not buffer.byteCount():
            self.level = 0
            return
        values = memoryview(buffer.constData().asstring(buffer.byteCount())).cast('h')[::4]
        rms = sqrt(sum(v * v for v in values) / len(values)) / 32768
        self.level = round(min(1, max(0, (rms - .008) * 8)), 3)
        self.sampled = monotonic()

    def send(self):
        if monotonic() >= self.expires:
            self.close()
            return
        if not self.peer or self.peer.bytesToWrite():
            return
        reader = self.reader
        timeline = reader.timeline
        binding = reader.name, timeline.digest
        if self.bound != binding:
            self.bound = binding
            self.level = 0
            try:
                track = performance.script(self.root, self.source, reader.name, timeline.path, timeline.digest)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                track = None  # Older or unchecked audio: mouth only, never guess a role.
            self.peer.sendTextMessage(json.dumps(dict(type='bind', edition=reader.name,
                                                      digest=timeline.digest, track=track), separators=(',', ':')))
        playing = reader.ready and reader.player.isPlaying()
        self.seq += 1
        packet = dict(type='position', seq=self.seq, digest=timeline.digest, edition=reader.name,
                      ms=reader.player.position() if reader.ready else reader.ms, playing=playing,
                      rate=reader.player.playbackRate(), mouth=self.level if playing and monotonic()-self.sampled < .12 else 0)
        self.peer.sendTextMessage(json.dumps(packet))

    def close(self):
        if not self.timer.isActive():
            return
        self.timer.stop()
        self.code = self.token = ''
        self.server.close()
        if self.peer:
            self.reader.player.setAudioBufferOutput(None)
            self.peer.close()
            self.peer = None
        self.report(None)
        self.deleteLater()
