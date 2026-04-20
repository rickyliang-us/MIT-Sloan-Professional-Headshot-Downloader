import { startTransition, useEffect, useEffectEvent, useState } from 'react'
import type { FormEvent } from 'react'

import './App.css'

type JobState = 'queued' | 'running' | 'packaging' | 'ready' | 'failed'

interface JobProgress {
  phase: string
  total_discovered: number
  downloaded: number
  skipped: number
  failed: number
  current_item: string | null
  message: string | null
}

interface JobSummary {
  url: string
  event_id: number | null
  album_id: number | null
  photo_count: number
  auth_status: string | null
  download_authorized: boolean
  notes: string[]
  artifact_name: string | null
}

interface JobStatusResponse {
  jobId: string
  state: JobState
  progress: JobProgress
  summary: JobSummary | null
  error: string | null
  downloadUrl: string | null
}

const sampleUrl = 'https://edcollierphotography.shootproof.com/gallery/MITMBA25/album/21566126'

const stateLabels: Record<JobState, string> = {
  queued: 'Queued',
  running: 'Downloading',
  packaging: 'Packaging ZIP',
  ready: 'Ready',
  failed: 'Failed',
}

function validateAlbumUrl(input: string) {
  try {
    const url = new URL(input)
    return /^\/gallery\/[^/]+\/album\/\d+\/?$/.test(url.pathname)
  } catch {
    return false
  }
}

function statusCopy(state: JobState, progress: JobProgress) {
  if (progress.message) {
    return progress.message
  }

  if (state === 'queued') {
    return 'Waiting for a download slot.'
  }
  if (state === 'packaging') {
    return 'Building the ZIP that your browser will download.'
  }
  if (state === 'ready') {
    return 'Your album ZIP is ready.'
  }
  if (state === 'failed') {
    return 'This job stopped before the ZIP was ready.'
  }
  return 'Talking to ED Collier Photography and pulling files now.'
}

export default function App() {
  const [albumUrl, setAlbumUrl] = useState('')
  const [albumPassword, setAlbumPassword] = useState('')
  const [formError, setFormError] = useState<string | null>(null)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [jobId, setJobId] = useState<string | null>(null)
  const [job, setJob] = useState<JobStatusResponse | null>(null)

  const fetchJobStatus = useEffectEvent(async (activeJobId: string) => {
    try {
      const response = await fetch(`/api/shootproof/jobs/${activeJobId}`)
      const payload = await response.json()

      if (!response.ok) {
        throw new Error(payload.error ?? 'Could not load job status.')
      }

      startTransition(() => {
        setJob(payload)
        setSubmitError(null)
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not load job status.'
      startTransition(() => setSubmitError(message))
    }
  })

  useEffect(() => {
    if (!jobId) {
      return
    }

    void fetchJobStatus(jobId)
    if (job && (job.state === 'ready' || job.state === 'failed')) {
      return
    }

    const interval = window.setInterval(() => {
      void fetchJobStatus(jobId)
    }, 2000)

    return () => window.clearInterval(interval)
  }, [fetchJobStatus, job, jobId])

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setFormError(null)
    setSubmitError(null)

    const normalizedUrl = albumUrl.trim()
    const normalizedPassword = albumPassword.trim()

    if (!validateAlbumUrl(normalizedUrl)) {
      setFormError('Enter a full ED Collier Photography album URL like the sample shown below.')
      return
    }

    if (!normalizedPassword) {
      setFormError('Album password is required.')
      return
    }

    setIsSubmitting(true)

    try {
      const response = await fetch('/api/shootproof/jobs', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          url: normalizedUrl,
          albumPassword: normalizedPassword,
        }),
      })
      const payload = await response.json()

      if (!response.ok) {
        throw new Error(payload.error ?? 'Could not start the download job.')
      }

      startTransition(() => {
        setJobId(payload.jobId)
        setJob(null)
      })
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Could not start the download job.'
      setSubmitError(message)
    } finally {
      setIsSubmitting(false)
    }
  }

  async function handleReset() {
    if (jobId) {
      try {
        await fetch(`/api/shootproof/jobs/${jobId}`, { method: 'DELETE' })
      } catch {
        // TTL cleanup on the backend is sufficient if explicit deletion fails.
      }
    }

    startTransition(() => {
      setAlbumUrl('')
      setAlbumPassword('')
      setFormError(null)
      setSubmitError(null)
      setJobId(null)
      setJob(null)
    })
  }

  const isWorking =
    isSubmitting || (job !== null && (job.state === 'queued' || job.state === 'running' || job.state === 'packaging'))

  return (
    <main className="shootproof-app">
      <section className="hero-shell">
        <div className="hero-copy">
          <p className="eyebrow">MIT Sloan - Headshot Auto Downloader</p>
          <h1>Turn your ED Collier Photography headshot album into one clean download.</h1>
          <p className="hero-lede">
            Paste the ED Collier Photography album link, enter the album password, and this tool
            will fetch the photos, package them into a ZIP, and hand that ZIP back to your browser.
          </p>
          <div className="hero-note-row">
            <span className="hero-pill">Single ZIP delivery</span>
            <span className="hero-pill">Browser saves to Downloads</span>
            <span className="hero-pill">No save path input</span>
          </div>
        </div>

        <div className="workspace-grid">
          <section className="panel panel-form">
            <div className="panel-heading">
              <h2>Start a download</h2>
              <p>
                This form only needs the ED Collier Photography album URL and the album password.
                The finished ZIP will download through your browser.
              </p>
            </div>

            <form className="form-stack" onSubmit={handleSubmit}>
              <label className="field">
                  <span className="field-label">ED Collier Photography URL</span>
                <input
                  name="albumUrl"
                  type="url"
                  placeholder={sampleUrl}
                  autoComplete="url"
                  value={albumUrl}
                  onChange={(event) => setAlbumUrl(event.target.value)}
                  disabled={isWorking}
                />
                <span className="field-hint">Use the full ED Collier Photography album link, not just the gallery root.</span>
              </label>

              <label className="field">
                <span className="field-label">Album password</span>
                <input
                  name="albumPassword"
                  type="password"
                  placeholder="Enter the album access code"
                  autoComplete="current-password"
                  value={albumPassword}
                  onChange={(event) => setAlbumPassword(event.target.value)}
                  disabled={isWorking}
                />
              </label>

              {formError ? <p className="banner banner-error">{formError}</p> : null}
              {submitError ? <p className="banner banner-error">{submitError}</p> : null}

              <div className="action-row">
                <button className="button button-primary" type="submit" disabled={isWorking}>
                  {isSubmitting ? 'Starting job...' : 'Build ZIP'}
                </button>
                <button
                  className="button button-secondary"
                  type="button"
                  onClick={handleReset}
                  disabled={isWorking}
                >
                  Reset
                </button>
              </div>
            </form>
          </section>

          <section className="panel panel-status">
            <div className="panel-heading">
              <h2>Job status</h2>
              <p>
                The download runs in the background. Keep this page open until the ZIP is ready, then
                use the download button.
              </p>
            </div>

            {job ? (
              <div className="status-stack">
                <div className={`status-badge status-${job.state}`}>
                  <span>{stateLabels[job.state]}</span>
                </div>

                <p className="status-copy">{statusCopy(job.state, job.progress)}</p>

                <div className="metric-grid">
                  <article className="metric-card">
                    <span className="metric-label">Discovered</span>
                    <strong>{job.progress.total_discovered || job.summary?.photo_count || 0}</strong>
                  </article>
                  <article className="metric-card">
                    <span className="metric-label">Downloaded</span>
                    <strong>{job.progress.downloaded}</strong>
                  </article>
                  <article className="metric-card">
                    <span className="metric-label">Skipped</span>
                    <strong>{job.progress.skipped}</strong>
                  </article>
                  <article className="metric-card">
                    <span className="metric-label">Failed</span>
                    <strong>{job.progress.failed}</strong>
                  </article>
                </div>

                <div className="summary-card">
                  <dl className="summary-grid">
                    <div>
                      <dt>Album ID</dt>
                      <dd>{job.summary?.album_id ?? 'Waiting...'}</dd>
                    </div>
                    <div>
                      <dt>Job ID</dt>
                      <dd>{job.jobId.slice(0, 8)}</dd>
                    </div>
                    <div>
                      <dt>Auth</dt>
                      <dd>{job.summary?.auth_status ?? 'Checking...'}</dd>
                    </div>
                    <div>
                      <dt>Current item</dt>
                      <dd>{job.progress.current_item ?? 'None yet'}</dd>
                    </div>
                  </dl>
                </div>

                {job.summary?.notes?.length ? (
                  <div className="notes-card">
                    {job.summary.notes.map((note) => (
                      <p key={note}>{note}</p>
                    ))}
                  </div>
                ) : null}

                {job.error ? <p className="banner banner-error">{job.error}</p> : null}

                {job.state === 'ready' && job.downloadUrl ? (
                  <div className="ready-card">
                    <p>
                      Your ZIP is ready. When you click below, your browser should save it to your normal
                      Downloads folder.
                    </p>
                    <a className="button button-primary" href={job.downloadUrl}>
                      Download ZIP
                    </a>
                  </div>
                ) : null}
              </div>
            ) : (
              <div className="empty-card">
                <p>No download job yet.</p>
                <p>Start with the form on the left and this panel will show live progress.</p>
              </div>
            )}
          </section>
        </div>
      </section>
    </main>
  )
}
