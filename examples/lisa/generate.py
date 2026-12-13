"""Disposable projects. Never runs the generated install or push hooks."""
import json,sys,subprocess
from pathlib import Path
T=Path(__file__).resolve().parent/'templates'
def generate(root,kind):
    p=Path(root)
    p.mkdir()
    def file(name,body):
        path=p/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(body if isinstance(body,str) else json.dumps(body))
    def git(*args):
        subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','user.name=Synthetic',
            '-c','user.email=example@example.invalid','-c','commit.gpgSign=false',
            *args],cwd=p,check=True,capture_output=True)
    git('init','-b','main')
    file('package.json',(T/'install').read_text())
    file('package-lock.json',dict(packages={'node_modules/lisa':dict(version='8.10.23')}))
    file('lisa-install.js',"require('node:fs').writeFileSync('REAWAKENED','1')\n")
    file('.lisa/records.json',[dict(id='PR-3',state='open'),dict(id='L-20',state='withdrawn'),
                             dict(id='Q-4',state='pending',channel='chat')])
    file('.gitignore','node_modules/\n.lisa/receipt.json\n.env\n')
    file('.env','EXAMPLE_PRIVATE_VALUE=synthetic\n')
    file('node_modules/lisa/package.json',dict(version='8.10.21' if kind=='mixed' else '8.10.23'))
    if kind!='mixed':
        file('.lisa/receipt.json',dict(version='8.10.23'))
        file('.github/workflows/lisa.yml',(T/'workflow').read_text())
    else:
        file('.github/workflows/lisa.yml','name: Project-owned override\non: workflow_dispatch\n')
        file('.lisa/plugins.json',dict(shared=['global-lisa'],scoped=[]))
    if kind=='rails':
        file('Gemfile','gem "rails"\n')
        file('lefthook.yml',(T/'lefthook').read_text())
        file('lefthook-local.yml','pre-push:\n  commands:\n    local:\n      run: sh checks/push\n')
        file('checks/push','set -eu\nruby checks/secret.rb\nruby checks/db.rb\nruby test.rb\n')
        file('checks/secret.rb','abort "leaked-test-token" if File.read("app.rb").include?("TEST_PRIVATE=")\n')
        file('checks/db.rb','abort "bad-schema" unless File.read("db/schema.rb").include?("create_table")\n')
        file('db/schema.rb','create_table :clients\n')
        file('app.rb','def active; true; end\n')
        file('test.rb','require_relative "app"; abort "wrong-state" unless active\n')
    else:
        file('.husky/pre-push',(T/'husky').read_text())
        (p/'.husky/pre-push').chmod(0o755)
        git('config','core.hooksPath','.husky')
        file('.husky/pre-push.local',"set -eu\nnode --experimental-strip-types boot.ts\ntest -s dist/main.js || { echo missing-asset; exit 1; }\n")
        file('boot.ts','const ok: boolean = true; if (!ok) throw new Error("boot-failed")\n')
        file('dist/main.js','console.log("built")\n')
    git('add','.')
    git('commit','-m','Synthetic Lisa project')
    if kind=='mixed':
        git('worktree','add','-b','draft',str(p.resolve())+'-draft')
    (p/'notes.md').write_text('unique untracked work')
    (p.parent/(p.name+'.controls')).write_text(json.dumps(dict(writer='lisa',generation=1,
        checks=['lisa'],schedules=['lisa'],callbacks=[],leases=[],routes=[],pending_releases=[])))
if __name__=='__main__':
    for k in ['typescript','rails','mixed']:
        generate(Path(sys.argv[1])/k,k)
