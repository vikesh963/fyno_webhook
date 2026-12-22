// Fyno webhook CI/CD on the shared k3s server. Started by hand: open the fyno-webhook job, Build Now.
// main -> tests -> build image -> rolling deploy to namespace "fyno" -> smoke test
// -> automatic rollback if the new version does not become healthy.
// Other projects are not affected: Jenkins runs one build at a time, test containers are capped
// at 1 CPU and removed afterwards, and Jenkins may only change the fyno namespace.
pipeline {
  agent any
  options {
    disableConcurrentBuilds()
    timestamps()
    timeout(time: 20, unit: 'MINUTES')
    buildDiscarder(logRotator(numToKeepStr: '20'))
  }
  environment {
    // Host names, comma separated; the first is the main address. To add a domain: point its
    // DNS A record at 216.48.183.171, put it first here, push, Build Now.
    FYNO_HOSTS = 'fynowebhook.taplend.in,fyno.216-48-183-171.sslip.io'
    SKIP_BOOTSTRAP = '1'                    // namespace + secrets exist; Jenkins may not read secrets
  }
  stages {
    stage('Test') {
      steps {
        script { env.TAG = sh(script: 'git rev-parse --short=12 HEAD', returnStdout: true).trim() }
        sh 'bash deploy/ci/test.sh "$BUILD_TAG"'
      }
    }
    stage('Build image') {
      steps {
        sh 'docker build -q -t fyno/webhook:$TAG -t fyno/webhook:latest .'
      }
    }
    stage('Deploy') {
      steps {
        sh 'NO_BUILD=1 bash deploy/deploy.sh "$FYNO_HOSTS"'
      }
      post {
        // maxUnavailable 0: a failed rollout leaves the old version serving; undo removes the new one.
        failure { sh 'kubectl -n fyno rollout undo deployment/fyno-api || true' }
      }
    }
    stage('Smoke test') {
      steps {
        sh '''
          HOST=${FYNO_HOSTS%%,*}
          for i in 1 2 3 4 5 6; do
            out=$(curl -s -m 10 "https://$HOST/health" || true)
            echo "$out" | grep -q '"db":true' && { echo "healthy: $out"; exit 0; }
            sleep 5
          done
          echo "not healthy: $out"; exit 1
        '''
      }
      post { failure { sh 'kubectl -n fyno rollout undo deployment/fyno-api || true' } }
    }
  }
  post {
    always {
      sh '''
        docker images fyno/webhook --format '{{.Tag}}' | grep -vx latest | tail -n +6 | xargs -r -I{} docker rmi fyno/webhook:{} >/dev/null 2>&1 || true
        docker image prune -f --filter label=fyno-ci=test >/dev/null 2>&1 || true
      '''
    }
  }
}
