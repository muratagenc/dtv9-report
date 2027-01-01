def parse_kv(text):
    out = {}
    for part in text.split(";"):
        k, v = part.split("=")
        out[k] = v
    return out
