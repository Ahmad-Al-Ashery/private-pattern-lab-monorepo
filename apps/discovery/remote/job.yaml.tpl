# One-off discovery run. Low impact by construction:
#   - hard CPU / memory limits, small requests, optional low PriorityClass
#   - nice 10 inside the container, no retries, deadline, auto-delete after finishing
#   - non-root (the run folder owner), no privilege escalation, all capabilities dropped
#   - pinned to the node that holds the run folder (hostPath); writes only inside it
apiVersion: batch/v1
kind: Job
metadata:
  name: ${job_name}
  namespace: ${namespace}
  labels: {app: pattern-discovery, run: ${run_label}}
spec:
  backoffLimit: 0
  activeDeadlineSeconds: ${deadline}
  ttlSecondsAfterFinished: 600
  template:
    metadata:
      labels: {app: pattern-discovery, run: ${run_label}}
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      nodeSelector: {kubernetes.io/hostname: ${node}}
${priority}      securityContext: {runAsUser: ${uid}, runAsGroup: ${gid}, runAsNonRoot: true}
      containers:
        - name: discovery
          image: ${image}
          imagePullPolicy: IfNotPresent
          command: ["/bin/sh", "-c"]
          args:
            - >-
              exec nice -n 10 python -m discovery.main
              --csv /work/in/transactions.csv --out /work/out --work /work/work
              --config /work/code/app/config.yaml
              --customer "$$CUSTOMER" --run-id "$$RUN_ID"
              --expected-rows "$$EXPECTED_ROWS" --workers "$$JOB_CPU"
          env:
            - {name: PYTHONPATH, value: /work/code/site:/work/code/app:/work/code/benchmark}
            - {name: PYTHONDONTWRITEBYTECODE, value: "1"}
            - {name: HOME, value: /tmp}
            - {name: CUSTOMER, value: ${customer}}
            - {name: RUN_ID, value: ${run_label}}
            - {name: EXPECTED_ROWS, value: ${expected_rows}}
            - {name: JOB_CPU, value: ${cpu_int}}
            - {name: OMP_NUM_THREADS, value: ${cpu_int}}
            - {name: OPENBLAS_NUM_THREADS, value: ${cpu_int}}
            - {name: MKL_NUM_THREADS, value: ${cpu_int}}
            - {name: POLARS_MAX_THREADS, value: ${cpu_int}}
          resources:
            requests: {cpu: 500m, memory: 2Gi}
            limits: {cpu: ${cpu}, memory: ${memory}}
          securityContext:
            allowPrivilegeEscalation: false
            capabilities: {drop: [ALL]}
          volumeMounts:
            - {name: run, mountPath: /work}
            - {name: tmp, mountPath: /tmp}
      volumes:
        - name: run
          hostPath: {path: ${run_dir}, type: Directory}
        - name: tmp
          emptyDir: {sizeLimit: 2Gi}
