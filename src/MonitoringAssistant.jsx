import React, {useEffect, useRef, useState} from 'react'
import {CalendarDays, Download, MessageSquareText, Send} from 'lucide-react'
import './monitoring-assistant.css'

const periods = [['day','일간','최근 24시간'],['week','주간','최근 7일'],['month','월간','최근 30일']]
const suggestions = ['최근 7일 어느 서버에서 대기 시간이 증가했나요?', '최근 7일 오류 현황은?', '오늘 요청은 몇 건인가요?']
const number = value => value == null ? '—' : value.toLocaleString('ko-KR')
const timestamp = value => new Intl.DateTimeFormat('ko-KR',{timeZone:'Asia/Seoul',dateStyle:'short',timeStyle:'short'}).format(new Date(value*1000))+' KST'
const ms = value => value == null ? '—' : `${number(value)} ms`
const delta = value => value == null ? '표본 부족' : `${value > 0 ? '+' : ''}${ms(value)}`

async function post(action, body) {
  const response = await fetch(`${import.meta.env.BASE_URL}api/monitoring-local/${action}`, {
    method:'POST', credentials:'same-origin', cache:'no-store',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify(body),
  })
  if (response.ok) return response
  let detail
  try {detail = (await response.json()).detail} catch { /* Dev proxy may be unavailable. */ }
  const message = response.status === 404 || detail === 'Not Found' ? null : detail
  throw new Error(typeof message === 'string' ? message : '로컬 분석 API에 연결할 수 없습니다. 백엔드 실행 설정을 확인해 주세요.')
}

function MetricTable({rows, label}) {
  return <div className="routing-analysis-table monitor-table"><table aria-label={label}>
    <thead><tr><th scope="col">서버</th><th scope="col">직전</th><th scope="col">이번</th><th scope="col">변화량</th><th scope="col">표본 · 직전 / 이번</th></tr></thead>
    <tbody>{rows.map(row=><tr key={row.server}><th scope="row">{row.server}</th><td>{ms(row.previous.ms)}</td><td>{ms(row.current.ms)}</td><td>{delta(row.delta_ms)}</td><td>{number(row.previous.n)} / {number(row.current.n)}건</td></tr>)}</tbody>
  </table></div>
}

function ReportTrend({trend, minCompare}) {
  if (!trend.some(row=>row.ms != null)) return null
  const peak = Math.max(...trend.map(row=>row.ms ?? 0))
  const unit = peak<=10 ? 1 : peak<=100 ? 10 : 100
  const cap = Math.max(unit,Math.ceil(peak/unit)*unit)
  const x = i => 40 + 460*i/(trend.length-1)
  const y = value => 105 - 78*value/cap
  const path = trend.map((point,i)=>point.ms==null||point.n<minCompare?'':`${i && trend[i-1].ms!=null && trend[i-1].n>=minCompare?'L':'M'}${x(i)},${y(point.ms)}`).join(' ')
  return <figure className="monitor-trend" aria-label="시간 구간별 배정 대기 P95">
    <figcaption>배정 대기 추이 <span>P95 · ms · {minCompare}건 미만은 점만 표시</span></figcaption>
    <svg viewBox="0 0 524 130" role="img" aria-label={`배정 대기 추이: ${trend.map(p=>`${p.label} ${ms(p.ms)}`).join(', ')}`}>
      {[0,cap/2,cap].map(v=><g key={v}><line x1="40" x2="500" y1={y(v)} y2={y(v)}/><text x="32" y={y(v)+4} textAnchor="end">{number(v)}</text></g>)}
      <path d={path} fill="none"/>
      {trend.map((p,i)=><g key={p.label}>
        {p.ms!=null&&<circle cx={x(i)} cy={y(p.ms)} r="3.4"><title>{p.label} · {ms(p.ms)} · {number(p.n)}건</title></circle>}
        {(i===0 || i===Math.floor(trend.length/2) || i===trend.length-1)&&<text x={x(i)} y="124" textAnchor="middle">{p.label.split(' ')[trend.length===6?1:0]}</text>}
      </g>)}
    </svg>
  </figure>
}

function ReportPreview({report, pending, download}) {
  const {current, previous, coverage} = report
  const period = periods.find(([id])=>id===report.period)[1]
  const rows = report.servers.map(row=>({server:row.name,...row.metrics.queue}))
  return <article className="monitor-preview" aria-labelledby="monitor-report-title">
    <div className="monitor-preview-head">
      <div><span className="monitor-label">{report.source==='example'?'예시 데이터 · 가상 수치':report.snapshot_at?'실제 QLess 운영 기록 · 읽기 전용':'로컬 운영 기록'}</span><h4 id="monitor-report-title">{period} 서버 운영 리포트</h4><p>{report.range}<br/><small>비교: {report.baseline}</small>{report.snapshot_at&&<><br/><small>운영 DB 스냅샷: {timestamp(report.snapshot_at)}</small></>}</p></div>
      <button className="monitor-button" type="button" onClick={download} disabled={Boolean(pending)}><Download size={16} aria-hidden="true"/>{pending==='pdf'?'PDF 만드는 중…':'PDF 다운로드'}</button>
    </div>
    <dl className="monitor-stats">
      <div><dt>기록 요청</dt><dd>{number(current.requests)}건</dd><small>직전 {number(previous.requests)}건</small></div>
      <div><dt>성공 완료</dt><dd>{current.requests?`${number(current.completed)}건`:'—'}</dd></div>
      <div><dt>운영 오류율</dt><dd>{current.error_rate==null?'—':`${number(current.error_rate)}%`}</dd>{current.requests>0&&<small>{number(current.failed)}건</small>}</div>
    </dl>
    {!current.requests&&<p className="monitor-notice">이 기간에 기록된 요청이 없습니다. 운영 상태를 판단할 수 없습니다.</p>}
    {coverage?.first!=null&&<p className="monitor-notice">자원 상태 관측: {timestamp(coverage.first)} ~ {timestamp(coverage.last)} · {number(coverage.polls)}회 조회</p>}
    <ReportTrend trend={report.trend} minCompare={report.min_compare}/>
    {rows.length>0&&<MetricTable rows={rows} label="서버별 배정 대기 P95 비교"/>}
    <div className="monitor-events">
      <h5>운영 오류와 관측 이상</h5>
      <p>{current.failure_breakdown.slice(0,3).map(row=>`${row.label} ${number(row.count)}건`).join(' · ')||'분류된 운영 오류 기록이 없습니다.'}</p>
      {coverage?.windows_count>0&&<p>상태 확인 불가 {number(coverage.windows_count)}구간 · 요청 실패나 서버 장애로 확정할 수 없습니다. 시각과 점검 순서는 PDF 상세 페이지에 있습니다.</p>}
      {report.events.length>0 ? <ul>{report.events.map((event,i)=><li key={i}><strong>{event.server}</strong> GPU 메모리 압박 · {event.start}{event.end?` ~ ${event.end}`:' · 종료 기록 없음'} {event.clipped?'(기간 내 구간)':''}</li>)}</ul> : <p>GPU 메모리 압박 기록이 없습니다. 기록만으로 정상 가동을 확인할 수 없습니다.</p>}
    </div>
    <p className="analysis-note">대기 시간은 라우터에서 서버를 배정할 때까지의 시간입니다. 두 기간 중 하나라도 표본이 {report.min_compare}건 미만이면 변화량을 표시하지 않습니다.</p>
  </article>
}

export default function MonitoringAssistant() {
  const [source,setSource] = useState('local')
  const [question,setQuestion] = useState('')
  const [messages,setMessages] = useState([])
  const [report,setReport] = useState(null)
  const [pending,setPending] = useState('')
  const [error,setError] = useState(null)
  const transcript = useRef(null)
  const busy = Boolean(pending)
  useEffect(()=>{if (transcript.current) transcript.current.scrollTop = 0},[messages])

  async function ask(value) {
    const text = value.trim()
    if (!text || busy) return
    setPending('chat'); setError(null)
    try {
      const answer = await (await post('chat',{source,question:text})).json()
      const id = crypto.randomUUID()
      setMessages(previous=>[{id,text,...answer},...previous.slice(0,2)]); setQuestion('')
    } catch (error) {setError({area:'chat',message:error.message})}
    finally {setPending('')}
  }

  async function generate(period) {
    if (busy) return
    setPending(period); setError(null)
    try {setReport(await (await post('report',{source,period})).json())}
    catch (error) {setError({area:'report',message:error.message})}
    finally {setPending('')}
  }

  async function download() {
    if (!report || busy) return
    const {source,period,as_of} = report
    setPending('pdf'); setError(null)
    try {
      const response = await post('report.pdf',{source,period,as_of})
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url; link.download = `qless-${period}-${source}.pdf`
      document.body.append(link); link.click(); link.remove()
      setTimeout(()=>URL.revokeObjectURL(url),1000)
    } catch (error) {setError({area:'report',message:error.message})}
    finally {setPending('')}
  }

  return <section className="routing-analysis-card monitor-assistant" aria-labelledby="monitor-assistant-title">
    <div className="monitor-heading">
      <div><span className="monitor-label">QLess 운영 도구 · 로컬 전용</span><h3 id="monitor-assistant-title">운영 챗봇과 리포트</h3><p>서버에 대해 물어보거나, 원하는 기간의 운영 기록을 보고서로 만드세요.</p></div>
      <label className="monitor-source">데이터 출처<select value={source} disabled={busy} onChange={event=>{setSource(event.target.value); setReport(null); setMessages([]); setError(null)}}><option value="local">로컬 운영 기록</option><option value="example">예시 데이터</option></select></label>
    </div>
    {source==='example'&&<p className="monitor-notice">예시 모드입니다. 답변과 보고서에는 가상 운영 수치가 표시됩니다.</p>}
    <div className="monitor-workspace">
      <div className="monitor-pane">
        <h4><MessageSquareText size={19} aria-hidden="true"/>운영 챗봇</h4>
        <div className="monitor-suggestions" aria-label="추천 질문">{suggestions.map(text=><button type="button" key={text} disabled={busy} onClick={()=>ask(text)}>{text}</button>)}</div>
        <div ref={transcript} className="monitor-messages" aria-live="polite" aria-relevant="additions text" tabIndex={messages.length ? 0 : undefined} aria-label={messages.length ? '최근 답변' : undefined}>
          {pending==='chat'&&<p className="monitor-progress">운영 기록을 확인하는 중입니다…</p>}
          {messages.map(entry=><article key={entry.id}>
            <p className="monitor-question">{entry.text}</p>
            <p>{entry.answer}</p>
            {entry.range&&<small>{entry.range}{entry.rows.length>0&&` · 비교: ${entry.baseline}`}{entry.snapshot_at&&<><br/>운영 DB 스냅샷: {timestamp(entry.snapshot_at)}</>}</small>}
            {entry.rows.length>0&&<MetricTable rows={entry.rows} label={`${entry.metric} 비교`}/>}
          </article>)}
        </div>
        <form className="monitor-form" onSubmit={event=>{event.preventDefault(); ask(question)}}>
          <label htmlFor="monitor-question">질문</label>
          <div><input id="monitor-question" type="text" placeholder="예: 어제 첫 응답 시간은?" maxLength={250} value={question} onChange={event=>setQuestion(event.target.value)} disabled={busy}/>
            <button type="submit" className="monitor-button monitor-primary" disabled={busy||!question.trim()}><Send size={15} aria-hidden="true"/>보내기</button></div>
        </form>
        {error?.area==='chat'&&<p className="monitor-error" role="alert">{error.message}</p>}
      </div>
      <div className="monitor-pane monitor-periods">
        <h4><CalendarDays size={19} aria-hidden="true"/>리포트 만들기</h4>
        <p>현재 시각 기준으로 집계하고, 직전 기간과 비교합니다.</p>
        {periods.map(([id,label,range])=><button key={id} className="monitor-button monitor-period" type="button" disabled={busy} aria-pressed={report?.period===id} onClick={()=>generate(id)}><strong>{label} 리포트 만들기</strong><span>{pending===id?'집계 중…':range}</span></button>)}
        <p className="analysis-note">시간대: 한국 표준시(KST)</p>
      </div>
    </div>
    <div aria-live="polite" className="monitor-report-status">{periods.some(([id])=>id===pending)?'보고서를 만드는 중입니다…':''}</div>
    {error?.area==='report'&&<p className="monitor-error" role="alert">{error.message}</p>}
    {report&&<ReportPreview report={report} pending={pending} download={download}/>}
  </section>
}
