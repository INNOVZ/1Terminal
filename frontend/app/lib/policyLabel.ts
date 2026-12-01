/** Display the returned policy version; do not infer a deployed marketing version. */
export function policyLabel(policy: string | null | undefined): string {
  const match = /^(?:atlas|alfa)-v(\d+\.\d+(?:\.\d+)?)(?:-|$)/i.exec(policy ?? "");
  return match ? `ALFA v${match[1]}` : "POLICY UNKNOWN";
}
