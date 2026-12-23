"""Socket lifecycle shared by the storage client and server."""

from typing import Optional

import zmq
import zmq.asyncio
import zmq.auth
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from zmq.auth.asyncio import AsyncioAuthenticator
from zmq.auth.thread import ThreadAuthenticator


class ReloadCertificatesHandler(FileSystemEventHandler):
    """Notify the owning context when the certificate directory changes."""

    def __init__(self, manager: "ZMQContextManager"):
        super().__init__()
        self.manager = manager

    def on_modified(self, event):
        self.manager.reload_certificates()


class ZMQContextManager:  # pylint: disable=too-many-instance-attributes
    """Own a sync or async ZMQ socket, or borrow an existing client socket."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        socket_type: zmq.SocketType,
        *,
        bind: Optional[str] = None,
        connect: Optional[str] = None,
        secret_key_file: Optional[str] = None,
        server_public_key_file: Optional[str] = None,
        public_keys_location: Optional[str] = None,
        secret_key: Optional[bytes] = None,
        public_key: Optional[bytes] = None,
        server_public_key: Optional[bytes] = None,
        socket: Optional[zmq.Socket] = None,
        timeout: Optional[float] = None,
    ):
        self.socket_type = socket_type
        if bind is None and connect is None:
            raise ValueError("Either 'bind' or 'connect' must be specified.")
        if bind is not None and connect is not None:
            raise ValueError("Both 'bind' and 'connect' cannot be specified.")
        self.bind = bind
        self.connect = connect
        self.secret_key = secret_key
        self.public_key = public_key
        self.server_public_key = server_public_key
        self.timeout = timeout

        if secret_key_file:
            self.public_key, self.secret_key = zmq.auth.load_certificate(secret_key_file)

        if (
            self.secret_key is not None
            and self.public_key is None
            or self.secret_key is None
            and self.public_key is not None
        ):
            raise ValueError("Both secret key and public key must be specified.")

        if server_public_key_file:
            self.server_public_key = zmq.auth.load_certificate(server_public_key_file)[0]

        self.public_keys_location = public_keys_location

        self.observer = None
        self.auth = None
        self.context = None
        self.socket = None
        self._external_socket = socket if socket is not None and not socket.closed else None

    def _create_socket(self, asyncio=False) -> zmq.Socket:
        """
        Creates and configures a ZeroMQ socket. Sets up security if required,
        and binds or connects the socket according to the specified settings.

        Returns:
            zmq.Socket: The configured ZeroMQ socket.
        """
        if self._external_socket:
            return self._external_socket
        if asyncio:
            self.context = zmq.asyncio.Context()
        else:
            self.context = zmq.Context()

        self.socket = self.context.socket(self.socket_type)
        self.auth = None

        if self.bind and self.secret_key:
            if asyncio:
                self.auth = AsyncioAuthenticator(self.context)
            else:
                self.auth = ThreadAuthenticator(self.context)
            self.auth.start()
            self.reload_certificates()
            self.auto_reload_certificates()
            self.socket.curve_server = True  # must come before bind

        if self.secret_key:
            self.socket.curve_secretkey = self.secret_key
            self.socket.curve_publickey = self.public_key

        if self.bind:
            self.socket.bind(self.bind)
        if self.connect:
            if self.server_public_key:
                self.socket.curve_serverkey = self.server_public_key
            self.socket.connect(self.connect)
        if self.timeout:
            timeout_ms = int(self.timeout * 1000)
            self.socket.setsockopt(zmq.RCVTIMEO, timeout_ms)
            self.socket.setsockopt(zmq.SNDTIMEO, timeout_ms)
        self.socket.setsockopt(zmq.LINGER, 0)
        return self.socket

    def reload_certificates(self):
        """Refresh trusted client certificates on a bound socket."""
        if self.public_keys_location and self.auth:
            self.auth.configure_curve(domain="*", location=self.public_keys_location)

    def auto_reload_certificates(self):
        """Watch the configured client certificate directory."""
        self.observer = Observer()
        self.observer.schedule(
            ReloadCertificatesHandler(self), self.public_keys_location, recursive=False
        )
        self.observer.start()

    def _close_socket(self) -> None:
        """
        Closes the ZeroMQ socket and the context, and stops the authenticator
        if it was started.
        """
        if self._external_socket:
            return
        if self.observer:
            self.observer.stop()
            self.observer.join()
        self.socket.close()
        if self.auth:
            self.auth.stop()
        self.context.term()

    def __enter__(self) -> zmq.Socket:
        return self._create_socket(asyncio=False)

    def __exit__(
        self, exc_type: Optional[type], exc_val: Optional[Exception], exc_tb: Optional[type]
    ) -> None:
        self._close_socket()

    async def __aenter__(self) -> zmq.Socket:
        return self._create_socket(asyncio=True)

    async def __aexit__(
        self, exc_type: Optional[type], exc_val: Optional[Exception], exc_tb: Optional[type]
    ) -> None:
        self._close_socket()
