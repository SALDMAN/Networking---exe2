
import argparse
import json
import socket
import sys
from typing import Any, Dict, Optional

from framing import MessageTooLargeError, recv_line, send_json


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
# Framing (imported from framing.py: recv_line, send_json)
# ======================================================================


# ======================================================================
# Connection
# ======================================================================

class Connection:

    def __init__(self, host: str, port: int, timeout: float = 30.0):
        self.sock = socket.create_connection(
            (host, port),
            timeout=timeout
        )
        self.buf = b""

    def request(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Send one framed JSON request and receive one JSON object response."""
        try:
            send_json(self.sock, payload)

            raw_line, self.buf = recv_line(self.sock, self.buf)
            if raw_line is None:
                return None

            response = json.loads(raw_line.decode("utf-8"))
            if not isinstance(response, dict):
                print("Invalid response from server: expected a JSON object.")
                return None

            return response

        except socket.timeout:
            print("Request timed out.")
            return None

        except MessageTooLargeError as e:
            print(f"Invalid response from server: {e}")
            return None

        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            print(f"Invalid response from server: {e}")
            return None

        except OSError as e:
            print(f"Communication error: {e}")
            return None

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


def _send_and_print(conn: Connection, payload: Dict[str, Any]) -> bool:
    """Send a request on `conn`, print the response, and return False on disconnect/error."""
    response = conn.request(payload)
    print_response(response)
    return response is not None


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

            if choice.lower() == "q":
                print("Closing client...")
                return

            # ----------------------------------------------------------
            # Option 1: Choose a preset expression
            # ----------------------------------------------------------

            elif choice == "1":

                print("\nChoose an expression:")

                for i, expr in enumerate(PRESET_EXPRESSIONS, start=1):
                    print(f"{i}) {expr}")

                selected = input("Enter expression number: ").strip()

                try:
                    index = int(selected) - 1
                except ValueError:
                    print("Invalid selection.")
                    continue

                if index < 0 or index >= len(PRESET_EXPRESSIONS):
                    print("Invalid selection.")
                    continue

                payload = build_calc_request(PRESET_EXPRESSIONS[index], use_cache)
                if not _send_and_print(conn, payload):
                    return

            # ----------------------------------------------------------
            # Option 2: Type an expression
            # ----------------------------------------------------------

            elif choice == "2":

                expr = input("Enter an expression: ").strip()

                if not expr:
                    print("Expression cannot be empty.")
                    continue

                payload = build_calc_request(expr, use_cache)
                if not _send_and_print(conn, payload):
                    return

            # ----------------------------------------------------------
            # Option 3: GPT prompt
            # ----------------------------------------------------------

            elif choice == "3":

                prompt = input("Enter your prompt: ").strip()

                if not prompt:
                    print("Prompt cannot be empty.")
                    continue

                payload = build_gpt_request(prompt, use_cache)
                if not _send_and_print(conn, payload):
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

    except OSError as e:

        sys.exit(f"Could not connect to {args.host}:{args.port}: {e}")


if __name__ == "__main__":
    main()
