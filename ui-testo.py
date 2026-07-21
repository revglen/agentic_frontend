import requests, json

url = "http://localhost:8000/redevelopment/research_stream"
payload = {"question": "What is the current RERA status of our project?", "history": []}

with requests.post(url, json=payload, stream=True, timeout=180) as resp:
    print("status:", resp.status_code)
    for line in resp.iter_lines(decode_unicode=True):
        if not line:
            continue
        print(repr(line))