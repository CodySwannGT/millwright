# How Homebrew installs this source. The next version bump copies it to Formula/millwright.rb, once this version is
# published: python3 .github/formula.py --write. Change it here, together with the files that it installs, and try it
# with a real Homebrew. No check does that.
class Millwright < Formula
  desc "Operate independent software factories and inspect mission readiness"
  homepage "https://github.com/CodySwannGT/millwright"
  url "https://github.com/CodySwannGT/millwright.git", tag: "v@VERSION@"
  version "@VERSION@"
  license "Apache-2.0"

  depends_on "rust" => :build
  depends_on "age"
  depends_on "node@22"
  depends_on "openssl@3"
  depends_on "python@3.13"

  def install
    ENV.prepend_path "PATH", Formula["node@22"].opt_bin
    system "cargo", "build", "--release", "--locked"
    system "npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"
    (libexec/"bin").install "target/release/millwright"
    libexec.install "scripts", "skills", "engine", "examples", "docs", "node_modules",
                    "package.json", "package-lock.json", "AGENTS.md", "CLAUDE.md", "README.md"
    paths = [Formula["python@3.13"].opt_libexec/"bin", Formula["openssl@3"].opt_bin,
             Formula["node@22"].opt_bin, Formula["age"].opt_bin]
    (bin/"millwright").write_env_script libexec/"bin/millwright", PATH: "#{paths.join(":")}:$PATH"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/millwright --version")
    assert_match "ssh", shell_output("#{bin}/millwright factory example ssh")
    assert_match "codex", shell_output("#{bin}/millwright factory agent")
    refute_path_exists testpath/".millwright/state.db"
  end
end
