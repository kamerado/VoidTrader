export function ComingSoon({ title, phase, children }: { title: string; phase: string; children: string }) {
  return (
    <section className="page">
      <div className="page-head">
        <h1>{title}</h1>
      </div>
      <div className="panel coming-soon">
        <span className="badge">{phase}</span>
        <p className="muted">{children}</p>
      </div>
    </section>
  );
}
