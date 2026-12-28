# A namespace with five open workflows, one of them signalled, and a finished one. Runs in the service `tools`.
set -e
for i in $(seq 60); do temporal operator cluster health 2>/dev/null | grep -q SERVING && break; sleep 2; done
temporal operator namespace create -n shop --retention 72h
for i in $(seq 60); do temporal workflow start -n shop --task-queue q --type Order --workflow-id order-0 --input '{"n": 0}' && break; sleep 2; done
for i in 1 2 3 4 5; do temporal workflow start -n shop --task-queue q --type Order --workflow-id order-$i --input "{\"n\": $i}"; done
temporal workflow signal -n shop -w order-1 --name paid --input '"yes"'
temporal workflow terminate -n shop -w order-0 --reason done
for i in $(seq 60); do [ "$(temporal workflow count -n shop | tr -dc 0-9)" = 6 ] && exit; sleep 1; done
exit 1
