from store import Store


def run(lines):
    """Run commands SET k v / GET k / DEL k / HAS k; return the list of outputs of GET/DEL/HAS ('nil' for none)."""
    s, out = Store(), []
    for line in lines:
        cmd, _, rest = line.partition(" ")
        if cmd == "SET":
            k, _, v = rest.partition(" ")
            s.set(k, v)
        elif cmd == "GET":
            out.append(s.get(rest, "nil"))
        elif cmd == "DEL":
            out.append(str(s.delete(rest)).lower())
        elif cmd == "HAS":
            out.append(str(rest in s).lower())
    return out
