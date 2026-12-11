# linkmon uninstaller - removes every object linkmon.rsc created.
# Log files (linkmon.*.txt) are left in place so you can still collect them;
# delete them from Files when you're done.
{
:local tag "linkmon"
/tool netwatch remove [find where comment=$tag]
/system logging remove [find where comment=$tag]
/system logging action remove [find where comment=$tag]
/system script remove [find where name="linkmon-record"]
:log info "linkmon removed"
:put "linkmon: removed (log files kept)"
}
