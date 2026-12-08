"""One OpenFlex console per Linux user."""

import os
from pathlib import Path
import time

from PySide6.QtCore import QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket


class SingleInstance(QObject):
    activation_requested = Signal()

    def __init__(self, directory=None):
        super().__init__()
        user_runtime = Path("/run/user", str(os.getuid()))
        runtime_root = user_runtime if user_runtime.is_dir() else Path("/tmp")
        self.directory = Path(directory or runtime_root / f"openflex-console-{os.getuid()}")
        self.directory.mkdir(mode=0o700, exist_ok=True)
        metadata = self.directory.lstat()
        if self.directory.is_symlink() or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
            raise OSError(f"Invalid OpenFlex runtime directory: {self.directory}")
        self.address = str(self.directory / "activate")
        self.lock = QLockFile(str(self.directory / "console.lock"))
        self.lock.setStaleLockTime(0)
        self.server = QLocalServer(self)
        self.server.newConnection.connect(self._accept_activation)
        self._owns_lock = False

    def acquire(self):
        """Return False after passing activation to the current owner."""
        deadline = time.monotonic() + 2
        while not self.lock.tryLock(0):
            if self.lock.error() != QLockFile.LockError.LockFailedError:
                raise OSError("Cannot lock the OpenFlex console")
            socket = QLocalSocket()
            socket.connectToServer(self.address)
            if socket.waitForConnected(100):
                socket.disconnectFromServer()
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        self._owns_lock = True
        QLocalServer.removeServer(self.address)
        if not self.server.listen(self.address):
            error = self.server.errorString()
            self.close()
            raise OSError(error)
        return True

    def _accept_activation(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            socket.close()
            socket.deleteLater()
            self.activation_requested.emit()

    def close(self):
        if self._owns_lock:
            self.server.close()
            self.lock.unlock()
            self._owns_lock = False
