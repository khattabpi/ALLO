"""A minimal SIP core and media relay on 10.46.0.1, for testing the call scripts offline.

It stands in for the P-CSCF, S-CSCF and RTPEngine: it challenges REGISTER, forwards the call
between two UEs, and relays their RTP. Faults are chosen with environment variables:
  LOSS_TO_CALLEE, LOSS_TO_CALLER  percent of RTP packets to drop in that direction
  REJECT_INVITES                  answer the first N INVITEs with 486 Busy Here
  DROP_BYE_REPLY                  1: lose the answer to every BYE
"""
import os
import re
import select
import socket

CORE = "10.46.0.1"
LOSS = {"callee": int(os.environ.get("LOSS_TO_CALLEE", 0)), "caller": int(os.environ.get("LOSS_TO_CALLER", 0))}
reject = int(os.environ.get("REJECT_INVITES", 0))


def udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((CORE, port))
    return s


sip = udp(5060)
relay = {"callee": udp(20000), "caller": udp(20002)}  # the socket that sends towards that party
contacts, party, media, seen = {}, {}, {}, {"callee": 0, "caller": 0}


def reply(text, status, extra=""):
    headers = [h for h in text.split("\r\n") if re.match(r"(Via|From|To|Call-ID|CSeq):", h)]
    return "\r\n".join([f"SIP/2.0 {status}", *headers]) + f"\r\n{extra}Content-Length: 0\r\n\r\n"


def rewrite_sdp(text, port, owner):
    m = re.search(r"c=IN IP4 (\S+)", text)
    if m:
        media[owner] = (m.group(1), int(re.search(r"m=audio (\d+)", text).group(1)))
        text = re.sub(r"c=IN IP4 \S+", f"c=IN IP4 {CORE}", text)
        text = re.sub(r"m=audio \d+", f"m=audio {port}", text)
    return text


print("ready", flush=True)
while True:
    for s in select.select([sip, *relay.values()], [], [])[0]:
        data, addr = s.recvfrom(8192)
        if s is not sip:
            # Packets from the caller arrive on the address it was given: the callee-side socket
            to = "callee" if s is relay["callee"] else "caller"
            seen[to] += 1
            dropped = seen[to] * LOSS[to] // 100 > (seen[to] - 1) * LOSS[to] // 100
            if to in media and not dropped:
                s.sendto(data, media[to])
            continue
        text = data.decode("latin1")
        method = text.split()[0]
        if method == "REGISTER":
            user = re.search(r"From: <sip:(\w+)@", text).group(1)
            if "Authorization:" in text:
                contacts[user] = addr
                sip.sendto(reply(text, "200 OK").encode(), addr)
            else:
                challenge = 'WWW-Authenticate: Digest realm="ims.lab", nonce="n1"\r\n'
                sip.sendto(reply(text, "401 Unauthorized", challenge).encode(), addr)
        elif method == "INVITE":
            if reject:
                reject -= 1
                sip.sendto(reply(text, "486 Busy Here").encode(), addr)
                continue
            party = {"caller": addr, "callee": contacts[re.search(r"INVITE sip:(\w+)@", text).group(1)]}
            seen = {"callee": 0, "caller": 0}
            sip.sendto(rewrite_sdp(text, 20002, "caller").encode("latin1"), party["callee"])
        elif method == "SIP/2.0" and re.search(r"CSeq: \d+ BYE", text) and os.environ.get("DROP_BYE_REPLY"):
            continue
        elif method == "SIP/2.0":
            sip.sendto(rewrite_sdp(text, 20000, "callee").encode("latin1"), party["caller"])
        else:
            sip.sendto(data, party["callee"])
