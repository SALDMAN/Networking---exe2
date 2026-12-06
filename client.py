
import argparse
import json
import socket
import sys
from typing import Any, Dict, Optional, Tuple


# ======================================================================
# Preset expressions
# ======================================================================

PRESET_EXPRESSIONS = [
    "1+2*3",
    "sin(max(2, 3*4, 5) / 7) * 3",
    "sqrt(16) + 2**10 % 7",
    "1 < 2 and 3 >= 4",
    "not (pi > 3) or e < 3",
    "1 < 2 < 3",
]


# ======================================================================
# Request builders
# ======================================================================

def build_calc_request(expr: str, use_cache: bool = True) -> Dict[str, Any]:
    return {
        "mode": "calc",
        "data": {"expr": expr},
        "options": {"cache": use_cache}
    }


def build_gpt_request(prompt: str, use_cache: bool = True) -> Dict[str, Any]:
    return {
        "mode": "gpt",
        "data": {"prompt": prompt},
        "options": {"cache": use_cache}
    }


def print_response(resp: Optional[Dict[str, Any]]) -> None:
    if resp is None:
        print("!! no response (connection closed by the other side)")
        return

    print(json.dumps(resp, ensure_ascii=False, indent=2))


# ======================================================================
# Framing (TODO 1)
# ======================================================================

def recv_line(sock: socket.socket, buf: bytes) -> Tuple[Optional[bytes], bytes]:
    """
    Receive one complete message ending with newline.

    Returns:
        (message_without_newline, remaining_buffer)

    If the peer closes the connection before a complete message:
        (None, remaining_buffer)
    """

    while True:

        if b"\n" in buf:
            line, _, rest = buf.partition(b"\n")
            return line, rest

        chunk = sock.recv(4096)

        if chunk == b"":
            return None, buf

        buf += chunk


# ======================================================================
# Connection (TODO 2, TODO 3)
# ======================================================================

class Connection:

    def __init__(self, host: str, port: int, timeout: float = 10.0):

        self.sock = socket.create_connection(
            (host, port),
            timeout=timeout
        )

        self.buf = b""

    # ------------------------------------------------------------------
    # TODO 2: Send one request and receive one response
    # ------------------------------------------------------------------

    def request(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:

        try:
            # Convert the dictionary to JSON
            message = json.dumps(payload, ensure_ascii=False)

            # Add newline framing
            message = message + "\n"

            # Convert to bytes
            message = message.encode("utf-8")

            # Send the request
            self.sock.sendall(message)

            # Receive one response
            response, self.buf = recv_line(self.sock, self.buf)

            # Check if the connection was closed
            if response is None:
                return None

            # Convert bytes to string
            response = response.decode("utf-8")

            # Convert JSON string to dictionary
            response = json.loads(response)

            return response

        except socket.timeout:
            print("Request timed out.")
            return None

        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            print(f"Invalid response from server: {e}")
            return None

        except OSError as e:
            print(f"Communication error: {e}")
            return None

    # ------------------------------------------------------------------
    # TODO 3: Close the connection cleanly
    # ------------------------------------------------------------------

    def close(self) -> None:

        # Check if socket is already closed
        if self.sock.fileno() == -1:
            return

        try:
            # Send FIN to the other side
            self.sock.shutdown(socket.SHUT_WR)

        except OSError:
            pass

        # Close the socket
        self.sock.close()

    # Support with Connection(...)
    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ======================================================================
# One-shot request
# ======================================================================

def request(
    host: str,
    port: int,
    payload: Dict[str, Any]
) -> Optional[Dict[str, Any]]:

    with Connection(host, port) as conn:
        return conn.request(payload)


# ======================================================================
# Interactive mode (TODO 4)
# ======================================================================

MENU = """
--- EX2 client -------------------------------------------
  1) calc  - pick a preset expression
  2) calc  - type an expression (arithmetic or logical)
  3) gpt   - type a prompt
  4) toggle cache option (currently: {cache})
  q) quit
----------------------------------------------------------
> """


def interactive_loop(conn: Connection) -> None:

    # Cache is enabled by default
    use_cache = True

    while True:

        try:
            # Display menu and get user's choice
            choice = input(MENU.format(cache=use_cache)).strip()

            # ----------------------------------------------------------
            # Option q: Quit
            # ----------------------------------------------------------

            if choice == "q":
                print("Closing client...")
                return

            # ----------------------------------------------------------
            # Option 1: Choose a preset expression
            # ----------------------------------------------------------

            elif choice == "1":

                print("\nChoose an expression:")

                # Display all preset expressions
                for i, expr in enumerate(PRESET_EXPRESSIONS, start=1):
                    print(f"{i}) {expr}")

                # Get expression number
                selected = input("Enter expression number: ").strip()

                # Check that input is a number
                if not selected.isdigit():
                    print("Invalid selection.")
                    continue

                index = int(selected) - 1

                # Check that the selected index exists
                if index < 0 or index >= len(PRESET_EXPRESSIONS):
                    print("Invalid selection.")
                    continue

                # Get selected expression
                expr = PRESET_EXPRESSIONS[index]

                # Build calc request
                payload = build_calc_request(expr, use_cache)

                # Send request using the SAME connection
                response = conn.request(payload)

                # Print server response
                print_response(response)

                if response is None:
                    print("Connection closed or no response received.")
                    return

            # ----------------------------------------------------------
            # Option 2: Type an expression
            # ----------------------------------------------------------

            elif choice == "2":

                expr = input("Enter an expression: ").strip()

                if not expr:
                    print("Expression cannot be empty.")
                    continue

                # Build calc request
                payload = build_calc_request(expr, use_cache)

                # Send request
                response = conn.request(payload)

                # Print response
                print_response(response)

                if response is None:
                    print("Connection closed or no response received.")
                    return

            # ----------------------------------------------------------
            # Option 3: GPT prompt
            # ----------------------------------------------------------

            elif choice == "3":

                prompt = input("Enter your prompt: ").strip()

                if not prompt:
                    print("Prompt cannot be empty.")
                    continue

                # Build GPT request
                payload = build_gpt_request(prompt, use_cache)

                # Send request
                response = conn.request(payload)

                # Print response
                print_response(response)

                if response is None:
                    print("Connection closed or no response received.")
                    return

            # ----------------------------------------------------------
            # Option 4: Toggle cache
            # ----------------------------------------------------------

            elif choice == "4":

                use_cache = not use_cache

                print(f"Cache is now: {use_cache}")

            # ----------------------------------------------------------
            # Invalid choice
            # ----------------------------------------------------------

            else:
                print("Invalid choice. Please choose 1, 2, 3, 4 or q.")

        except (KeyboardInterrupt, EOFError):
            print("\nExiting interactive mode...")
            return


# ======================================================================
# Main (GIVEN)
# ======================================================================

def main() -> None:

    ap = argparse.ArgumentParser(
        description="EX2 client (calc / gpt over JSON TCP)"
    )

    ap.add_argument("--host", default="127.0.0.1")

    ap.add_argument("--port", type=int, default=5555)

    ap.add_argument(
        "--mode",
        choices=["calc", "gpt"],
        help="one-shot mode; omit for the interactive menu"
    )

    ap.add_argument("--expr", help="expression for --mode calc")

    ap.add_argument("--prompt", help="prompt for --mode gpt")

    ap.add_argument(
        "--no-cache",
        action="store_true",
        help="send options.cache=false"
    )

    args = ap.parse_args()

    try:

        # Interactive mode
        if args.mode is None:

            with Connection(args.host, args.port) as conn:
                interactive_loop(conn)

            return

        # Calc mode
        if args.mode == "calc":

            if not args.expr:
                sys.exit("Missing --expr")

            payload = build_calc_request(
                args.expr,
                not args.no_cache
            )

        # GPT mode
        else:

            if not args.prompt:
                sys.exit("Missing --prompt")

            payload = build_gpt_request(
                args.prompt,
                not args.no_cache
            )

        # Send one request
        print_response(
            request(args.host, args.port, payload)
        )

    except ConnectionRefusedError:

        sys.exit(
            f"Could not connect to {args.host}:{args.port} "
            "- is the server/proxy running?"
        )


if __name__ == "__main__":
    main()
