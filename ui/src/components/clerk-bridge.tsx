import { SignIn, useAuth } from "@clerk/clerk-react"
import { useEffect } from "react"

import { setAuthTokenGetter } from "@/lib/controlplane"

export function ClerkBridge() {
  const { getToken, isLoaded, isSignedIn } = useAuth()

  useEffect(() => {
    if (!isLoaded) return
    if (!isSignedIn) {
      setAuthTokenGetter(null)
      return
    }
    setAuthTokenGetter(() => getToken())
    return () => setAuthTokenGetter(null)
  }, [getToken, isLoaded, isSignedIn])

  if (!isLoaded || isSignedIn) return null
  return (
    <div className="border-b border-border/70 p-4">
      <SignIn routing="hash" />
    </div>
  )
}
