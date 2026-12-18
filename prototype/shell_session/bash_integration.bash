# Minimal OSC 133 shell integration for the Null block prototype (bash 5.x).
# Sourced via: bash --noprofile --rcfile <this file> -i
#
# Markers emitted:
#   133;D;<exit>  command finished (status of previous command)
#   133;A         prompt / new block start
#   133;B         prompt end, shell ready for input (start of command line)
#   133;C         command line accepted, output about to start (PS0)

PS1='\[\e]133;D;$?\a\e]133;A\a\][null \W]\$ \[\e]133;B\a\]'
PS2='\[\e]133;A;k=s\a\]> '
PS0=$'\e]133;C\a'
HISTFILE=/dev/null
set +o history
