/* Geocentric spacecraft motion for orbit.py.

   Build with the GNU Scientific Library:
     cc -O2 -Wall -shared -fPIC gravity.c -o gravity.so -lgsl -lgslcblas -lm

   Units are km, s and m^2/kg. Vectors are geocentric J2000. The caller chooses
   the origin of the time axis (TT seconds) and supplies everything that depends
   on the date, so no epoch is built into this file.

   Forces: Earth to degree 4 zonals and the degree 2 sectorial term, Sun, Moon,
   Venus, Jupiter and Saturn as point masses, and radiation pressure along the
   Sun line with a penumbra. */

#include <math.h>
#include <string.h>
#include <gsl/gsl_errno.h>
#include <gsl/gsl_odeiv2.h>

#define BODIES 5
#define COLUMNS (3*BODIES + 3) /* body positions, then the Earth pole */

static const double AU = 149597870.7;
static const double SUN_RADIUS = 695700.;
static const double EARTH_RADIUS = 6378.1363;
static const double EARTH_GM = 398600.435507;
static const double EARTH_SPIN = 7.2921151467e-5; /* rad/s */
static const double J2 = 1.08262668e-3, J3 = -2.5324e-6, J4 = -1.6199e-6;
static const double C22 = 1.574536e-6, S22 = -0.90387e-6; /* unnormalized */
static const double PRESSURE = 4.56e-9; /* km/s^2 at 1 au for 1 m^2/kg */

/* DE440 values in the order of the table: Sun, Moon, Venus, Jupiter, Saturn. */
static const double BODY_GM[BODIES] = {
    132712440041.279, 4902.800118, 324858.592, 126712764.1, 37940584.8};

struct model {
    const double *table; /* rows of COLUMNS values */
    int rows;
    double spacing;   /* s between rows */
    double origin;    /* row at t = 0 */
    double era;       /* Earth rotation angle at t = 0, rad */
    double area_mass; /* effective area to mass ratio, m^2/kg */
};

/* Four point Lagrange interpolation. Fail outside the table. */
static int interpolate(const struct model *m, double t, double *value)
{
    double u = t/m->spacing + m->origin;
    if (!(u >= 1. && u < m->rows - 2))
        return GSL_EBADFUNC;
    int i = (int)u;
    const double *row = m->table + (i - 1)*COLUMNS;
    u -= i;
    double c0 = -u*(u - 1)*(u - 2)/6, c1 = (u + 1)*(u - 1)*(u - 2)/2;
    double c2 = -(u + 1)*u*(u - 2)/2, c3 = (u + 1)*u*(u - 1)/6;
    for (int j = 0; j < COLUMNS; j++)
        value[j] = c0*row[j] + c1*row[j + COLUMNS]
                 + c2*row[j + 2*COLUMNS] + c3*row[j + 3*COLUMNS];
    return GSL_SUCCESS;
}

/* Visible fraction of the Sun, linear across the penumbra of the Earth. */
static double sunlight(const double *r, double r2, const double *to_sun, double distance)
{
    double behind = -(r[0]*to_sun[0] + r[1]*to_sun[1] + r[2]*to_sun[2])/distance;
    if (behind <= 0.)
        return 1.;
    double off_axis = sqrt(fmax(0., r2 - behind*behind));
    double penumbra = SUN_RADIUS*behind/distance;
    return fmax(0., fmin(1., .5 + .5*(off_axis - EARTH_RADIUS)/penumbra));
}

static int rhs(double t, const double y[], double dydt[], void *params)
{
    const struct model *m = params;
    double value[COLUMNS];
    double *acc = dydt + 3;
    double r2 = y[0]*y[0] + y[1]*y[1] + y[2]*y[2], r = sqrt(r2);

    if (interpolate(m, t, value) != GSL_SUCCESS)
        return GSL_EBADFUNC;
    /* GSL retries with a shorter step, so only a real impact or NaN fails. */
    if (!(r > EARTH_RADIUS))
        return GSL_EDOM;

    /* Point mass and zonal harmonics about the pole of date. */
    const double *pole = value + 3*BODIES;
    double f = EARTH_GM/(r*r2), q = EARTH_RADIUS/r, q2 = q*q;
    double h = (y[0]*pole[0] + y[1]*pole[1] + y[2]*pole[2])/r, h2 = h*h;
    double z2 = J2*q2, z3 = J3*q2*q, z4 = J4*q2*q2;
    double radial = z2*1.5*(5*h2 - 1) + z3*2.5*h*(7*h2 - 3)
                  + z4*15./8*(21*h2*h2 - 14*h2 + 1);
    double axial = z2*3*h + z3*1.5*(5*h2 - 1) + z4*2.5*h*(7*h2 - 3);
    for (int j = 0; j < 3; j++) {
        dydt[j] = y[3 + j];
        acc[j] = f*(y[j]*(radial - 1) - r*axial*pole[j]);
    }

    /* Equatorial ellipticity. The drift of the pole is negligible here. */
    double angle = 2*(m->era + EARTH_SPIN*t);
    double a = C22*cos(angle) - S22*sin(angle), b = C22*sin(angle) + S22*cos(angle);
    double v = (a*(y[0]*y[0] - y[1]*y[1]) + 2*b*y[0]*y[1])/r2;
    for (int j = 0; j < 3; j++)
        acc[j] -= 15*f*q2*v*y[j];
    acc[0] += 6*f*q2*(a*y[0] + b*y[1]);
    acc[1] += 6*f*q2*(b*y[0] - a*y[1]);

    /* Third bodies relative to the accelerated geocenter. */
    for (int k = 0; k < BODIES; k++) {
        const double *body = value + 3*k;
        double to[3] = {body[0] - y[0], body[1] - y[1], body[2] - y[2]};
        double d2 = to[0]*to[0] + to[1]*to[1] + to[2]*to[2], d = sqrt(d2);
        double g2 = body[0]*body[0] + body[1]*body[1] + body[2]*body[2];
        double direct = 1/(d2*d), indirect = 1/(g2*sqrt(g2));
        for (int j = 0; j < 3; j++)
            acc[j] += BODY_GM[k]*(body[j]*(direct - indirect) - direct*y[j]);
        if (k == 0) { /* radiation pressure pushes away from the Sun */
            double push = PRESSURE*AU*AU*direct*m->area_mass*sunlight(y, r2, to, d);
            for (int j = 0; j < 3; j++)
                acc[j] -= push*to[j];
        }
    }
    return GSL_SUCCESS;
}

/* Integrate a state of position, velocity and area to mass ratio from start to
   each of the times, which must run monotonically away from start. Write six
   values per time. Return zero or a code from gsl_errno.h. */
int propagate(const double *state, double start, const double *table, int rows,
              double spacing, double origin, double era,
              const double *times, int count, double *out)
{
    struct model m = {table, rows, spacing, origin, era, state[6]};
    gsl_odeiv2_system system = {rhs, NULL, 6, &m};
    double t = start, y[6];
    int status = GSL_SUCCESS;

    if (count < 1)
        return GSL_SUCCESS;
    gsl_set_error_handler_off();
    gsl_odeiv2_driver *driver = gsl_odeiv2_driver_alloc_y_new(
        &system, gsl_odeiv2_step_rk8pd, times[count - 1] < start ? -10. : 10.,
        1.e-13, 2.e-13);
    if (driver == NULL)
        return GSL_ENOMEM;
    gsl_odeiv2_driver_set_hmax(driver, spacing);
    gsl_odeiv2_driver_set_nmax(driver, 1000000); /* steps between two times */
    memcpy(y, state, sizeof y);
    for (int i = 0; i < count && status == GSL_SUCCESS; i++) {
        if (times[i] != t)
            status = gsl_odeiv2_driver_apply(driver, &t, times[i], y);
        if (status == GSL_SUCCESS)
            memcpy(out + 6*i, y, sizeof y);
    }
    gsl_odeiv2_driver_free(driver);
    return status;
}
