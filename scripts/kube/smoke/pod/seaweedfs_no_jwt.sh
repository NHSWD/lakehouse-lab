# run in the SeaweedFS pod, whose loopback the IP white list trusts: what is refused here needs a JWT
deny http://127.0.0.1:8888/
deny -X DELETE http://127.0.0.1:8888/lakehouse-smoke-probe
deny http://127.0.0.1:8080/999999,0100000000
deny -d x http://127.0.0.1:8080/999999,0100000000
echo done
