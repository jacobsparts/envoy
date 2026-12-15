
import base64
import threading, socket, time, unittest
from unittest.mock import Mock, patch
import app_core as a
from cgroup_manager import SystemdScopeManager as M

class SafetyTests(unittest.TestCase):
    def service(self):
        s = a.EnvoyService.__new__(a.EnvoyService)
        s._lock = threading.Lock(); s._sessions = {}
        s._scope_manager = Mock(); s._registry = Mock(); s._tmp_tracker = Mock()
        return s

    def test_empty_registry_never_enumerates_or_stops_global_units(self):
        s = self.service(); s._registry.rows.return_value = []
        s._resume_registered_sessions()
        s._scope_manager.active_units.assert_not_called()
        s._scope_manager.stop_unit.assert_not_called()
        s._scope_manager.stop_session.assert_not_called()

    def test_failed_adoption_keeps_live_worker_and_registry(self):
        s = self.service()
        s._registry.rows.return_value = [dict(sid='deadbeef', path='/', cmd=['bash'], cwd='/', login=True, extra_env={}, prompt_sentinel='')]
        s._scope_manager.scope_active.return_value = True
        with patch.object(a, 'WorkerSession', side_effect=RuntimeError('socket unavailable')):
            s._resume_registered_sessions()
        s._scope_manager.stop_session.assert_not_called()
        s._registry.remove.assert_not_called()

    def test_stale_adoption_discards_metadata_without_stop(self):
        s = self.service(); s._registry.rows.return_value = [dict(sid='deadbeef')]
        s._scope_manager.scope_active.return_value = False
        with patch.object(a, 'remove_socket_dir') as remove:
            s._resume_registered_sessions()
        s._registry.remove.assert_called_once_with('deadbeef')
        s._scope_manager.stop_session.assert_not_called()

    def test_reaper_does_not_kill_worker_on_socket_loss(self):
        s = self.service(); worker = Mock(sid='deadbeef', alive=False)
        s._sessions['deadbeef'] = worker
        s._scope_manager.scope_active.return_value = True
        s._reap_sessions()
        worker.detach.assert_called_once(); worker.cleanup.assert_not_called()
        s._registry.remove.assert_not_called()

    def test_successful_adoption_and_shutdown_preserve_worker(self):
        s = self.service(); s._web_lock = None
        s._registry.rows.return_value = [dict(sid='deadbeef', path='/', cmd=['bash'], cwd='/', login=True, extra_env={}, prompt_sentinel='')]
        s._scope_manager.scope_active.return_value = True
        worker = Mock(sid='deadbeef')
        with patch.object(a, 'WorkerSession', return_value=worker): s._resume_registered_sessions()
        self.assertIs(s._sessions['deadbeef'], worker)
        s.shutdown()
        worker.detach.assert_called_once(); worker.cleanup.assert_not_called()
        s._scope_manager.close.assert_called_once_with(stop_scopes=False)

    def test_manager_close_defaults_safe_and_explicit_close_is_local(self):
        m = M.__new__(M); m.stop_thread = Mock(); m.session_ids = Mock(return_value=['deadbeef'])
        m.stop_session = Mock(); m.active_units = Mock(side_effect=AssertionError('global enumeration'))
        m.close(); m.stop_session.assert_not_called()
        m.close(stop_scopes=True); m.stop_session.assert_called_once_with('deadbeef')

    def test_statistics_loop_only_reads(self):
        m = M.__new__(M); m._lock = threading.Lock(); m._cache = {'deadbeef': {}}
        m._stop = Mock(); m._stop.wait.side_effect = [False, True]; m.refresh_seconds = 1
        m.refresh = Mock(); m._run = Mock(side_effect=AssertionError('systemctl'))
        m._refresh_loop(); m.refresh.assert_called_once_with({'deadbeef'})

    def test_control_eof_unblocks_pending_calls(self):
        w = a.WorkerSession.__new__(a.WorkerSession)
        w._control_sock, peer = socket.socketpair()
        w._control_lock = threading.Lock(); w._control_ready = threading.Condition()
        w._control_ready_flag = threading.Event(); w._control_ready_flag.set()
        w._lock = threading.Lock(); w._pending_ready = threading.Condition(w._lock)
        w._pending_control = {}; w._next_control_id = 1; w._exit_status_ready = threading.Event()
        w._collect_push_payloads_locked = Mock(return_value=[]); w._dispatch_push_notifications = Mock()
        w.alive = True
        thread = threading.Thread(target=w._control_loop); thread.start()
        result = []
        def request():
            try: w._call_control({'type':'status'})
            except Exception as exc: result.append(exc)
        caller = threading.Thread(target=request); caller.start()
        peer.recv(4096); peer.close()
        caller.join(2); thread.join(2)
        self.assertFalse(caller.is_alive()); self.assertFalse(thread.is_alive())
        self.assertTrue(result); self.assertFalse(w.alive)
        with self.assertRaises(RuntimeError): w._call_control({'type':'status'})
        w._control_sock.close()

class OutputReconnectTests(unittest.TestCase):
    def setUp(self):
        self.session = s = a.WorkerSession.__new__(a.WorkerSession)
        s.sid = "test-output"
        s.alive = True
        s.closing = s.detached = False
        s._lock = threading.Lock()
        s._pending_ready = threading.Condition(s._lock)
        s._output_stop = threading.Event()
        s._output_cursor = None
        s._socket_paths = {"output": "/unused/output.sock"}
        s.clients = {"client": a.ClientState("client", "lead")}
        s._push_callbacks = {}
        for name in ("control", "input", "output"):
            sock, peer = self.socket_pair()
            setattr(s, f"_{name}_sock", sock)
            if name == "output":
                self.old_peer = peer

    def socket_pair(self):
        sockets = socket.socketpair()
        for sock in sockets:
            self.addCleanup(sock.close)
        return sockets

    def start_reader(self):
        thread = threading.Thread(target=self.session._output_loop, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.session._close_sockets)
        return thread

    def wait_for_cursor(self, offset):
        s = self.session
        with s._pending_ready:
            self.assertTrue(s._pending_ready.wait_for(
                lambda: s._output_cursor == offset, timeout=3))

    def test_output_eof_replays_missing_bytes_and_resumes_without_duplicates(self):
        s = self.session
        replacement, peer = self.socket_pair()
        s._call_control = Mock(return_value={
            "output": base64.b64encode(b"abcdef").decode("ascii"),
            "output_offset": 6,
        })
        with patch.object(a, "registry_connect", side_effect=[
            ConnectionRefusedError(), replacement,
        ]) as connect:
            self.start_reader()
            self.old_peer.sendall(a.encode_output_frame(0, b"abc"))
            self.wait_for_cursor(3)
            self.old_peer.sendall(a.encode_output_frame(3, b"def")[:-1])
            self.old_peer.close()
            peer.sendall(a.encode_output_frame(3, b"def") +
                         a.encode_output_frame(6, b"ghi"))
            self.wait_for_cursor(9)
            self.assertEqual(connect.call_count, 2)
        with s._lock:
            self.assertEqual(bytes(s.clients["client"].output), b"abcdefghi")
            self.assertTrue(s.alive)
            self.assertFalse(s.closing)
        s._call_control.assert_called_with({"type": "snapshot"}, timeout=5)

    def test_shutdown_does_not_install_replacement_socket_in_flight(self):
        s = self.session
        replacement, _ = self.socket_pair()
        s._call_control = Mock(return_value={"output": "", "output_offset": 0})
        connecting = threading.Event()
        allow_connect = threading.Event()

        def connect(*args, **kwargs):
            connecting.set()
            allow_connect.wait(3)
            return replacement

        with patch.object(a, "registry_connect", side_effect=connect):
            thread = self.start_reader()
            try:
                self.old_peer.close()
                self.assertTrue(connecting.wait(3))
                s._close_sockets()
            finally:
                allow_connect.set()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertIsNot(s._output_sock, replacement)
            self.assertEqual(replacement.fileno(), -1)


if __name__ == "__main__":
    unittest.main()
