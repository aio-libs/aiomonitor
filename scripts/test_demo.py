#!/usr/bin/env python3
"""
Test script for aiomonitor demo.py

Spawns examples/demo.py as a background process, waits for port 20102 to become
connectable, runs HTTP test requests, and cleans up processes.
"""

import argparse
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional


class TestRunner:
    def __init__(
        self,
        delay: float = 0.0,
        timeout: float = 30.0,
        request_timeout: float = 10.0,
    ):
        self.delay = delay
        self.timeout = timeout
        self.request_timeout = request_timeout
        self.demo_process: Optional[subprocess.Popen] = None
        self.cleanup_done = False

    @staticmethod
    def is_port_open(host: str, port: int) -> bool:
        """Check whether something is already listening on the port."""
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except OSError:
            return False

    def wait_for_port(self, host: str, port: int, timeout: float = 30.0) -> bool:
        """Wait for a port to become connectable while the demo is running."""
        start_time = time.time()
        while time.time() - start_time < timeout:
            if self.demo_process is not None and self.demo_process.poll() is not None:
                print(f"demo.py exited early with code {self.demo_process.returncode}")
                return False
            if self.is_port_open(host, port):
                return True
            time.sleep(0.1)
        return False

    def cleanup(self):
        """Clean up background processes."""
        if self.cleanup_done:
            return

        if self.demo_process:
            try:
                self.demo_process.terminate()
                try:
                    self.demo_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.demo_process.kill()
                    self.demo_process.wait()
            except ProcessLookupError:
                pass
            self.demo_process = None

        self.cleanup_done = True

    def signal_handler(self, signum, frame):
        """Handle interrupt signals."""
        print(f"\nReceived signal {signum}, cleaning up...")
        self.cleanup()
        sys.exit(1)

    def run_http_request(
        self,
        method: str,
        url: str,
        headers: Optional[List[str]] = None,
        data: Optional[str] = None,
    ) -> tuple[int, str]:
        """Run HTTP request using curl."""
        cmd = [
            "curl",
            "-sS",
            "--max-time",
            str(self.request_timeout),
            "-w",
            "%{http_code}",
            "-X",
            method.upper(),
        ]

        if headers:
            for header in headers:
                cmd.extend(["-H", header])

        if data:
            cmd.extend(["-d", data])

        cmd.append(url)

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.request_timeout + 5
            )
            if result.returncode != 0:
                return 0, f"Curl error: {result.stderr.strip()}"

            # curl -w "%{http_code}" puts the status code at the end
            output = result.stdout
            if len(output) >= 3:
                status_code = int(output[-3:])
                response_body = output[:-3]
            else:
                status_code = 0
                response_body = output

            return status_code, response_body

        except subprocess.TimeoutExpired:
            return 0, "Request timeout"
        except subprocess.CalledProcessError as e:
            return 0, f"Curl error: {e}"
        except ValueError:
            return 0, f"Invalid response: {result.stdout}"

    def run_test(
        self,
        method: str = "GET",
        url: Optional[str] = None,
        headers: Optional[List[str]] = None,
        data: Optional[str] = None,
        host: str = "localhost",
        port: int = 20102,
        path: str = "/",
    ):
        """Run the complete test."""
        # Set up signal handlers
        signal.signal(signal.SIGINT, self.signal_handler)
        signal.signal(signal.SIGTERM, self.signal_handler)

        # Build URL from components if not provided
        if url is None:
            url = f"http://{host}:{port}{path}"

        try:
            # Start demo.py
            demo_path = Path(__file__).parent.parent / "examples" / "demo.py"
            if not demo_path.exists():
                print(f"Error: demo.py not found at {demo_path}")
                return 1

            # Refuse to run against a demo that is already running.
            for check_host, check_port in (("localhost", 8090), (host, port)):
                if self.is_port_open(check_host, check_port):
                    print(
                        f"Error: {check_host}:{check_port} is already in use;"
                        " stop the running demo first"
                    )
                    return 1

            print(f"Starting demo.py from {demo_path}")
            # Let the demo write to our stdout/stderr so startup errors are visible.
            self.demo_process = subprocess.Popen([sys.executable, str(demo_path)])

            # Wait for the sample HTTP server to be ready (port 8090)
            print("Waiting for a sample HTTP server on port 8090...")
            if not self.wait_for_port("localhost", 8090, self.timeout):
                print(f"Timeout waiting for port 8090 after {self.timeout}s")
                return 1

            # Wait for monitor webui port to be ready
            print(f"Waiting for the monitor webui port {host}:{port}...")
            if not self.wait_for_port(host, port, self.timeout):
                print(f"Timeout waiting for port {host}:{port} after {self.timeout}s")
                return 1

            print("Both ports are ready!")

            # Apply delay if specified
            if self.delay > 0:
                print(f"Waiting {self.delay}s before making request...")
                time.sleep(self.delay)

            # Make HTTP request
            print(f"Making {method} request to {url}")
            status_code, response_body = self.run_http_request(
                method, url, headers, data
            )

            # Output results
            print(f"\nStatus Code: {status_code}")
            print("Response Body:")
            print(response_body)

            if status_code == 0:
                print("Error: the request failed")
                return 1
            return 0

        except Exception as e:
            print(f"Error: {e}")
            return 1
        finally:
            self.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Test aiomonitor demo.py HTTP server")
    parser.add_argument(
        "--method", "-X", default="GET", help="HTTP method (default: GET)"
    )
    parser.add_argument(
        "--url",
        "-u",
        help="Full URL to test (overrides host/port/path)",
    )
    parser.add_argument(
        "--host",
        default="localhost",
        help="Host to connect to (default: localhost)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=20102,
        help="Port to connect to (default: 20102)",
    )
    parser.add_argument(
        "--path",
        default="/",
        help="URL path component (default: /)",
    )
    parser.add_argument(
        "--header",
        "-H",
        action="append",
        dest="headers",
        help="HTTP headers (can be used multiple times)",
    )
    parser.add_argument("--data", "-d", help="Request body data")
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Delay in seconds before making request (default: 0)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Timeout in seconds for port availability (default: 30)",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=10.0,
        help="Timeout in seconds for the HTTP request (default: 10)",
    )

    args = parser.parse_args()

    runner = TestRunner(
        delay=args.delay,
        timeout=args.timeout,
        request_timeout=args.request_timeout,
    )
    return runner.run_test(
        method=args.method,
        url=args.url,
        headers=args.headers,
        data=args.data,
        host=args.host,
        port=args.port,
        path=args.path,
    )


if __name__ == "__main__":
    sys.exit(main())
