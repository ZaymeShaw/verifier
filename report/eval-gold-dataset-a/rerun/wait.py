import json,time,urllib.request,sys
J='6aca2cdaf9564d69bd935a9231becf54'
def st():
    r=urllib.request.Request('http://127.0.0.1:8039/api/batch_status',json.dumps({"project":"llm_probe_loop","job_id":J}).encode(),{'Content-Type':'application/json'})
    return json.load(urllib.request.urlopen(r,timeout=60))
last=-1
while True:
    try: s=st()
    except Exception as e: print('err',e,flush=True); time.sleep(300); continue
    if s.get('done')!=last: last=s.get('done'); print(time.strftime('%H:%M'),s.get('status'),s.get('done'),'/',s.get('total'),flush=True)
    if s.get('status')!='running': break
    time.sleep(1200)
