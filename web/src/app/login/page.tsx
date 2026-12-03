"use client"

import { useEffect, useState } from "react"
import { useRouter } from "next/navigation"
import { Activity, ArrowLeft, Loader2, MailCheck } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { post } from "@/lib/api"
import { cn } from "@/lib/utils"

type Mode = "signin" | "signup" | "forgot"
// After a right password (or a new account), or a reset request: a code is in the inbox.
type Step = { kind: "verify" | "login" | "reset"; email: string } | null
type Answer = { next?: "verify" | "login"; email?: string; account?: string }

const RESEND_S = 60

export default function LoginPage() {
  const router = useRouter()
  const [mode, setMode] = useState<Mode>("signin")
  const [step, setStep] = useState<Step>(null)
  const [name, setName] = useState("")
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [busy, setBusy] = useState(false)

  const signup = mode === "signup"
  const ready = email.includes("@") &&
    (mode === "forgot" ? true : signup ? name.trim() && password.length >= 10 : password)

  async function run(fn: () => Promise<void>) {
    setBusy(true)
    setError("")
    try {
      await fn()
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  function submit(e: React.FormEvent) {
    e.preventDefault()
    run(async () => {
      if (mode === "forgot") {
        await post("/api/auth/forgot", { email })
        setStep({ kind: "reset", email: email.trim().toLowerCase() })
        return
      }
      const r = await post<Answer>(signup ? "/api/auth/signup" : "/api/auth/login",
                                   signup ? { name: name.trim(), email, password } : { email, password })
      if (r.next) setStep({ kind: r.next, email: r.email ?? email })
      else router.push("/")
    })
  }

  function switchTo(m: Mode) {
    setMode(m)
    setError("")
  }

  return (
    <div className="glow grid min-h-screen place-items-center px-4">
      <div className="w-full max-w-sm space-y-6">
        <div className="flex flex-col items-center gap-3 text-center">
          <div className="grid size-11 place-items-center rounded-xl bg-primary text-primary-foreground shadow-lg shadow-primary/20">
            <Activity className="size-5" />
          </div>
          <div>
            <h1 className="text-xl font-semibold tracking-tight">PSX Desk</h1>
            <p className="text-sm text-muted-foreground">AI research and a demo account for the Pakistan Stock Exchange</p>
          </div>
        </div>
        {step ? (
          <CodeStep step={step} onBack={() => { setStep(null); setError("") }}
                    onDone={() => router.push("/")} />
        ) : (
        <Card>
          <CardHeader>
            {mode === "forgot" ? (
              <button type="button" onClick={() => switchTo("signin")}
                      className="flex w-fit items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
                <ArrowLeft className="size-4" />Back to sign in</button>
            ) : (
            <div className="grid grid-cols-2 gap-1 rounded-lg bg-muted p-1" role="tablist">
              {([["signin", "Sign in"], ["signup", "Create account"]] as const).map(([m, label]) => (
                <button key={m} type="button" role="tab" aria-selected={mode === m} onClick={() => switchTo(m)}
                  className={cn("rounded-md py-1.5 text-sm font-medium transition",
                    mode === m ? "bg-background text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground")}>
                  {label}
                </button>
              ))}
            </div>
            )}
            <CardTitle className="pt-3">
              {signup ? "Create your demo account" : mode === "forgot" ? "Reset your password" : "Welcome back"}
            </CardTitle>
            <CardDescription>
              {signup
                ? "You get Rs 1,000,000 of demo money, your own watchlist and price alerts."
                : mode === "forgot"
                  ? "Enter your email. If it has an account, we'll send a code to set a new password."
                  : "Sign in with your email and password."}
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={submit} className="grid gap-4">
              {signup && (
                <div className="grid gap-2">
                  <Label htmlFor="name">Name</Label>
                  <Input id="name" value={name} onChange={(e) => setName(e.target.value)}
                         autoComplete="name" maxLength={60} autoFocus />
                </div>
              )}
              <div className="grid gap-2">
                <Label htmlFor="email">Email</Label>
                <Input id="email" type="email" value={email} onChange={(e) => setEmail(e.target.value)}
                       autoComplete="email" autoFocus={!signup} />
                {signup && <p className="text-xs text-muted-foreground">We&apos;ll send a code to confirm it.</p>}
              </div>
              {mode !== "forgot" && (
              <div className="grid gap-2">
                <div className="flex items-baseline justify-between">
                  <Label htmlFor="pw">Password</Label>
                  {!signup && (
                    <button type="button" onClick={() => switchTo("forgot")}
                            className="text-xs text-muted-foreground hover:text-primary">Forgot password?</button>
                  )}
                </div>
                <Input id="pw" type="password" value={password}
                       onChange={(e) => setPassword(e.target.value)}
                       autoComplete={signup ? "new-password" : "current-password"} />
                {signup && <p className="text-xs text-muted-foreground">At least 10 characters.</p>}
              </div>
              )}
              {error && <p className="text-sm text-loss" role="alert">{error}</p>}
              <Button type="submit" disabled={busy || !ready}>
                {busy && <Loader2 className="animate-spin" />}
                {signup ? "Create account" : mode === "forgot" ? "Send reset code" : "Sign in"}
              </Button>
            </form>
          </CardContent>
        </Card>
        )}
        <p className="text-center text-xs text-muted-foreground">
          Demo money only. Research, not licensed financial advice.
        </p>
      </div>
    </div>
  )
}

const COPY = {
  verify: { title: "Confirm your email", why: "to confirm it's yours", button: "Confirm and continue" },
  login: { title: "Check your email", why: "because this is a new device or browser", button: "Sign in" },
  reset: { title: "Set a new password", why: "if it has an account", button: "Set password and sign in" },
} as const

/** The six-digit code from the email (and, for a reset, the new password). */
function CodeStep({ step, onBack, onDone }: { step: NonNullable<Step>; onBack: () => void; onDone: () => void }) {
  const [code, setCode] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [note, setNote] = useState("")
  const [busy, setBusy] = useState(false)
  const [wait, setWait] = useState(RESEND_S)
  const copy = COPY[step.kind]
  const reset = step.kind === "reset"
  const digits = code.replace(/\D/g, "")
  const ready = digits.length === 6 && (!reset || password.length >= 10)

  useEffect(() => {
    if (wait <= 0) return
    const t = setTimeout(() => setWait((w) => w - 1), 1000)
    return () => clearTimeout(t)
  }, [wait])

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError("")
    try {
      if (reset) await post("/api/auth/reset", { email: step.email, code: digits, password })
      else await post("/api/auth/code", { email: step.email, code: digits, purpose: step.kind })
      onDone()
    } catch (err) {
      setError((err as Error).message)
      setBusy(false)
    }
  }

  async function resend() {
    setError("")
    setWait(RESEND_S)
    try {
      await post("/api/auth/code/resend", { email: step.email, purpose: step.kind })
      setNote("A new code is on its way. Only the newest code works.")
    } catch (err) {
      setError((err as Error).message)
    }
  }

  return (
    <Card>
      <CardHeader>
        <button type="button" onClick={onBack}
                className="flex w-fit items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
          <ArrowLeft className="size-4" />Back</button>
        <div className="flex items-center gap-2 pt-3">
          <MailCheck className="size-5 text-primary" />
          <CardTitle>{copy.title}</CardTitle>
        </div>
        <CardDescription>
          We sent a 6-digit code to <span className="font-medium text-foreground">{step.email}</span>{" "}
          {copy.why}. It expires in 10 minutes.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="grid gap-4">
          <div className="grid gap-2">
            <Label htmlFor="code">Code</Label>
            <Input id="code" value={code} autoFocus inputMode="numeric" autoComplete="one-time-code"
                   maxLength={7} placeholder="123456"
                   className="h-12 text-center font-mono text-2xl tracking-[0.4em]"
                   onChange={(e) => setCode(e.target.value.replace(/[^\d ]/g, ""))} />
          </div>
          {reset && (
            <div className="grid gap-2">
              <Label htmlFor="newpw">New password</Label>
              <Input id="newpw" type="password" value={password} autoComplete="new-password"
                     onChange={(e) => setPassword(e.target.value)} />
              <p className="text-xs text-muted-foreground">
                At least 10 characters. Every device signed in to your account will be signed out.</p>
            </div>
          )}
          {error && <p className="text-sm text-loss" role="alert">{error}</p>}
          {note && !error && <p className="text-sm text-muted-foreground">{note}</p>}
          <Button type="submit" disabled={busy || !ready}>
            {busy && <Loader2 className="animate-spin" />}{copy.button}
          </Button>
          <p className="text-center text-xs text-muted-foreground">
            No email? Check spam, or{" "}
            {wait > 0
              ? <span className="tabular">send a new code in {wait}s</span>
              : <button type="button" onClick={resend} className="text-primary hover:underline">send a new code</button>}
            .
          </p>
        </form>
      </CardContent>
    </Card>
  )
}
