"""Lets containers on the Docker bridge reach services that listen on 127.0.0.1 only."""
import socket, sys, threading
def pump(a, b):
    try:
        while data := a.recv(65536): b.sendall(data)
    except OSError: pass
    finally:
        for s in (a, b):
            try: s.shutdown(socket.SHUT_RDWR)
            except OSError: pass
def serve(host, port):
    server = socket.create_server((host, port))
    while True:
        client, _ = server.accept()
        try: target = socket.create_connection(("127.0.0.1", port))
        except OSError: client.close(); continue
        for pair in ((client, target), (target, client)): threading.Thread(target=pump, args=pair, daemon=True).start()
threads = [threading.Thread(target=serve, args=(sys.argv[1], int(p))) for p in sys.argv[2:]]
[t.start() for t in threads]
