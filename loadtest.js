
import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
    stages: [
        { duration: '30s', target: 100 },
        { duration: '2m', target: 100 },
        { duration: '30s', target: 0 },
    ],

    maxRedirects: 0,

    thresholds: {
        http_req_failed: [
            {
                threshold: 'rate<0.01',
                abortOnFail: true,
                delayAbortEval: '30s'
            }
        ],
        http_req_duration: ['p(95)<1000'],
        checks: ['rate>0.99'],
    },

    summaryTrendStats: [
        'avg', 'min', 'med', 'max',
        'p(90)', 'p(95)', 'p(99)'
    ],

    summaryTimeUnit: 'ms',
};

export default function () {
    const response = http.get(
        'http://3.78.15.130/login',
        {
            timeout: '10s',
        }
    );

    check(response, {
        'Status is 200': (r) => r.status === 200,
        'Response body is not empty': (r) =>
            r.body && r.body.length > 0,
    });

    sleep(1);
}
