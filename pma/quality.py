"""Read-only local quality metrics. No prompt, text, or identifier is sent to the cloud."""
import json
from collections import Counter,defaultdict
from datetime import datetime,timedelta
from pathlib import Path
from . import duetime,status,search
from .config import ROOT, EMBED_DIM

def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

def report(c, root=ROOT, now=None):
    root=Path(root)
    now=now or datetime.now().astimezone()
    today=now.date()
    all_rows=c.execute("SELECT * FROM cards WHERE kind='event_index' ORDER BY updated_at").fetchall()
    states=Counter()
    groups=defaultdict(list)
    issues=[]
    tracked=stale=corrected=0
    def flag(kind,title,why,cid=None):
        issues.append(dict(kind=kind,title=title,why=why,card_id=cid))
    for r in all_rows:
        states[r['state']]+=1
        meta=json.loads(r['meta_json'] or '{}')
        if r['state'] in ('archived','superseded') or meta.get('superseded_by'):
            corrected+=bool(meta.get('superseded_by'))
            continue
        if r['subject_key'] and r['state'] in ('active','cooling','grayed'):
            groups[r['event_type'],r['subject_key']].append(r)
        info=status.freshness(r,now=now)
        age=(now-status._parse_dt(r['updated_at'])).total_seconds()/86400
        if info and r['state']=='active':
            tracked+=1
            if info['is_stale']:
                stale+=1
                flag('状态',r['title'],f"{info['policy']} · {int(age)} 天未更新",r['id'])
        elif r['event_type'] in ('constraint','reference','project','decision') and r['state']=='active':
            threshold=3 if r['event_type']=='project' else 90
            if age>=threshold:
                flag('复核',r['title'],f"超过 {threshold} 天复核周期",r['id'])
    conflicts=0
    for group in groups.values():
        if len(group)>1:
            conflicts+=1
            for r in group:
                flag('冲突', r['title'],f"同主体有 {len(group)} 条可见记录，核对后再合并",r['id'])
    # Inspect direct neighbours of corrected records. Never auto-rewrite the neighbours.
    linked=c.execute("""SELECT DISTINCT n.id,n.title FROM cards old
          JOIN edges e ON e.from_id=old.id OR e.to_id=old.id
          JOIN cards n ON n.id=CASE WHEN e.from_id=old.id THEN e.to_id ELSE e.from_id END
          WHERE json_extract(old.meta_json,'$.superseded_by') IS NOT NULL
          AND n.id<>json_extract(old.meta_json,'$.superseded_by')
          AND n.state IN ('active','cooling','grayed') AND n.kind='event_index'
          AND e.state<>'archived' AND n.updated_at<old.updated_at""")
    for r in linked:
        flag("关联",r["title"],"相连记录已纠正，核对本卡是否仍引用旧信息",r["id"])
    opened=c.execute("SELECT * FROM tasks WHERE status NOT IN ('done','cancelled','failed') ORDER BY due_time").fetchall()
    candidates={r["task_id"] for r in search._load_candidates(c,*search._filter_sql({}),channel="task")}
    overdue=covered=0
    for r in opened:
        if r['id'] not in candidates:
            flag("漏检",r["title"],"未进入任务检索候选集",r["card_id"])
        else:
            covered+=1
        due=duetime.resolve(r['due_time'],now=datetime.fromisoformat(r["created_at"]))
        if (duetime.days_until(due,now=now) or 0)<0:
            overdue+=1
            flag("逾期",r['title'],f"截止 {due['date']} · 请确认实际进度",r['card_id'])
    def one(q,*args):
        return c.execute(q,args).fetchone()[0]
    bad=c.execute("""SELECT c.id,c.title FROM cards c LEFT JOIN raw_segments r ON r.id=c.raw_segment_id
        WHERE c.kind='event_index' AND ((c.raw_segment_id IS NOT NULL AND
        (r.id IS NULL OR r.card_id<>c.id OR r.char_count<>length(r.text))) OR
        (c.raw_segment_id IS NULL AND EXISTS(SELECT 1 FROM raw_segments x WHERE x.card_id=c.id)))""").fetchall()
    for r in bad:
        flag("写入",r['title'],"原文指针或长度不一致",r['id'])
    vector=one("""SELECT count(distinct c.id) FROM cards c JOIN card_embeddings e ON e.card_id=c.id
       WHERE c.kind='event_index' AND e.dim=? AND length(e.vector)=4*e.dim""",EMBED_DIM)
    version_count=one("SELECT COUNT(*) FROM memory_versions")
    kinds=Counter(r[0] for r in c.execute("SELECT status FROM error_cards"))
    cases=read_json(root/"tests/behavior_cases.json").get("cases",[])
    auto={r["error_card_id"] for r in cases if r["kind"]=="auto" and r.get("check")}
    tested=0
    for r in c.execute("SELECT * FROM error_cards ORDER BY occurred_at DESC"):
        tested+=r['id'] in auto
        if r['status'] in ('open','text_only') or r['recurrence']>0:
            flag("纠错",r["scene"][:85],f"{r['severity']} · 复发 {r['recurrence']} 次 · "+
                 ("有自动用例" if r['id'] in auto else "待补自动用例"))
    dates=[(today-timedelta(days=i)).isoformat() for i in reversed(range(30))]
    days={d:dict(day=d,search=0,empty=0,fallback=0,expand=0,failed=0,updates=0,fixes=0,forgot=0)
          for d in dates}
    for day,action,result,detail in c.execute("""SELECT date(ts,'+8 hours'),action,result,detail FROM audit
           WHERE julianday(ts)>=julianday(?,'-8 hours')""",(dates[0],)):
        row=days.get(day)
        if not row: continue
        if action=='search.query':
            row["search"]+=1
            row["empty"]+="status=no_result" in (detail or "")
            row["fallback"]+="retrieval=lexical" in (detail or "")
        if action=='expand.get':
            row["expand"]+=1
            row["failed"]+=result!='ok'
        if action=='feedback.wrong' and result=='ok': row["fixes"]+=1
        if action in ('cards.create','cards.update') and result=='ok': row["updates"]+=1
        if action in ('card.cool','card.gray','card.archive') and result=='ok': row['forgot']+=1
    cache=root/"data/quality"
    summaries=[read_json(cache/(d+".json")) for d in dates]
    checks=[s for s in summaries if s.get("date")]
    jobs=read_json(cache/'jobs.json')
    for job in jobs.values():
        job["late"]=(now-datetime.fromisoformat(job["checked"])).total_seconds()>3600
    snaps=root/"data/snapshots"
    gaps=[d for d in dates[-14:] if not (snaps/("pma-"+d.replace("-","")+".db")).is_file()
          and (d!=dates[-1] or (now.hour,now.minute)>=(3,10))]
    priority=["漏检","写入","冲突","逾期","纠错","关联","状态","复核"]
    issues.sort(key=lambda i:priority.index(i["kind"]))
    return dict(at=now.isoformat(timespec='seconds'),cards=one("SELECT COUNT(*) FROM cards"),
        indexed=len(all_rows),vector=vector,states=states,tracked=tracked,stale=stale,
        conflicts=conflicts,opened=len(opened),covered=covered,overdue=overdue,
        errors=sum(kinds.values()),guarded=kinds["guarded"],tested=tested,corrected=corrected,
        repeats=one("SELECT COUNT(*) FROM error_recurrences"),versions=version_count,
        raw_errors=len(bad),issues=issues,days=list(days.values()),gaps=gaps,
        checks=checks,jobs=jobs)

def evaluate(c, embedder):
    """Run on a read-only snapshot. Never feed holdout examples into training."""
    hits=total=neg_ok=neg=expired=degraded=0
    task_cards={r['id'] for r in search._load_candidates(c,*search._filter_sql({}),channel="task")}
    def run(q,channel):
        nonlocal degraded
        res=search.search(c,embedder,dict(query=q,top_k=5,channel=channel),probe=True)
        degraded+=int(res['degraded'])
        return res["results"]
    for r in c.execute("SELECT * FROM eval_cases WHERE split='holdout_p2'"):
        expected=set(json.loads(r["expected_json"]))
        if not r["expect_no_result"] and not expected & task_cards:
            expired+=1
            continue
        result=run(r['query'],'task')
        if r["expect_no_result"]:
            neg+=1
            neg_ok+=not result
        else:
            total+=1
            hits+=bool(expected & {i["card_id"] for i in result})
    task_total=task_hit=0
    for r in c.execute("SELECT id,title FROM tasks WHERE status NOT IN ('done','cancelled','failed')"):
        task_total+=1
        task_hit+=any(i["task"]["task_id"]==r["id"] for i in run(r['title'],'task'))
    # Each actual correction supplies a regression pair. The old title is the query.
    corrected=passed=0
    for r in c.execute("""SELECT id,title FROM cards WHERE kind='event_index' AND
        (superseded_by IS NOT NULL OR json_extract(meta_json,'$.superseded_by') IS NOT NULL)"""):
        from .versioning import validity
        target=validity(c,c.execute("SELECT * FROM cards WHERE id=?",(r['id'],)).fetchone(),"local")["superseded_by"]
        if target:
            corrected+=1
            ids=[i["card_id"] for i in run(r["title"],"event")]
            passed+=target in ids and (r["id"] not in ids or ids.index(target)<ids.index(r["id"]))
    return dict(hit=hits,total=total,neg_ok=neg_ok,negative=neg,expired=expired,degraded=degraded,
                task_hit=task_hit,task_total=task_total,corrected=corrected,passed=passed)
