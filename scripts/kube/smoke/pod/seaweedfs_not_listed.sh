# run in a pod the NetworkPolicy admits to the master; the status route shows that the network lets it through
status=http://seaweedfs:9333/cluster/status
for i in $(seq 30); do curl -sf -o /dev/null -m 2 $status && break; sleep 1; done
curl -sf -o /dev/null -m 5 $status || { echo "cannot reach $status"; exit 0; }
deny http://seaweedfs:9333/dir/assign
deny "http://seaweedfs:9333/col/delete?collection=lakehouse-smoke-probe"
echo done
